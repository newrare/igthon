"""Tests for the scheduler's catch-up and streaming-subscription behaviour.

Covers the missed-run catch-up (last-scheduled-fire helper, run persistence,
startup replay) and that epics holding an open position stay subscribed to the
live feed through the hourly tradable refresh, so a trade's price history keeps
recording until it closes.
"""

import asyncio
import logging
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.core.scheduler import (
    AUTO_OPEN_REFUSAL,
    NOTIFY_REFUSAL,
    BotScheduler,
    validate_strategy_selection,
)
from src.entry.base import EntryIntent
from src.entry.open_allincrease import OpenAllIncrease
from src.entry.open_basket import OpenBasket
from src.entry.open_five import OpenFive
from src.entry.open_momentum import OpenMomentum
from src.entry.open_ranking import OpenRanking
from src.entry.open_saferanking import OpenSafeRanking
from src.entry.open_steady import OpenSteady
from src.execution.trading import TradeConfig
from src.exit.zones import GroupPlanReport, MemberValuation
from src.exit.zones.base import DayBook
from src.feed.price_buffer import Candle, EpicBuffer, PriceBuffer
from src.markets.market_scanner import MarketInfo
from src.models.database import Base
from src.models.job_preference import JobPreference
from src.models.position import Position, PositionState


@pytest.fixture
async def session_factory():
    """In-memory SQLite session factory with the schema created."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _make_scheduler(session_factory) -> BotScheduler:
    """Build a BotScheduler with mocked services and a real session factory."""
    settings = MagicMock()
    settings.strategy_hour_close = 17
    settings.allow_same_day_reopen = True  # global .env policy (real bool)
    settings.allow_recovery_revert = False  # global .env policy (real bool)
    return BotScheduler(
        settings=settings,
        client=MagicMock(),
        buffer=MagicMock(),
        market_data=MagicMock(),
        recorder=MagicMock(),
        epics=[],
        session_factory=session_factory,
        candle_store=MagicMock(),
        streaming=None,
    )


class TestActiveSelection:
    """The active open/stop/close names are read straight from settings.

    The ``.env`` file is the single source of truth: there is no runtime
    switching or persistence, so these properties are plain read-only views used
    by the dashboard header.
    """

    def test_active_names_reflect_settings(self):
        sched = _make_scheduler(MagicMock())
        sched._settings.open_strategy = "open_donchian"
        sched._settings.stop_strategy = "stop_support"
        sched._settings.close_zonestart = "hold"
        sched._settings.close_zonemarge = "hold"
        sched._settings.close_zonesecure = "hold"
        sched._settings.close_zoneprofit = "trailing_ratchet"
        assert sched.active_strategy_name == "open_donchian"
        assert sched.active_stop_distance_name == "stop_support"
        assert sched.active_close_zone_names == (
            "hold",
            "hold",
            "hold",
            "trailing_ratchet",
        )
        assert sched.active_close_profile_name == "hold/hold/hold/trailing_ratchet"


class TestOpenEpicGuarded:
    """The per-epic open lock serialises the gate + order placement so two
    concurrent callers (analysis tick, manual dashboard open, two browser tabs)
    can never both pass the duplicate-epic gate and place two orders.
    """

    def test_lock_is_per_epic_and_stable(self):
        sched = _make_scheduler(MagicMock())
        assert sched._open_lock("A") is sched._open_lock("A")  # same epic reused
        assert sched._open_lock("A") is not sched._open_lock("B")  # distinct epics

    async def test_gate_refusal_short_circuits_open(self):
        sched = _make_scheduler(MagicMock())
        opened = False

        class _Trading:
            async def can_open_intent(
                self,
                intent,
                *,
                allow_short=False,
                allow_reopen=False,
                buf=None,
                **gates,
            ):
                return False, "Epic IX.D.DAX.IFMM.IP already open"

            async def open_from_intent(self, intent, buf, **kwargs):
                nonlocal opened
                opened = True
                return object()

        intent = SimpleNamespace(epic="IX.D.DAX.IFMM.IP", direction="BUY")
        position, reason = await sched.open_epic_guarded(_Trading(), intent, None)
        assert position is None
        assert reason == "Epic IX.D.DAX.IFMM.IP already open"
        assert opened is False  # never reaches the order when the gate refuses

    async def test_success_returns_position_and_no_reason(self):
        sched = _make_scheduler(MagicMock())
        sentinel = object()

        class _Trading:
            async def can_open_intent(
                self,
                intent,
                *,
                allow_short=False,
                allow_reopen=False,
                buf=None,
                **gates,
            ):
                return True, "ok"

            async def open_from_intent(self, intent, buf, **kwargs):
                return sentinel

        intent = SimpleNamespace(epic="E", direction="BUY")
        position, reason = await sched.open_epic_guarded(_Trading(), intent, None)
        assert position is sentinel
        assert reason is None

    async def test_buffer_arms_the_spread_gate_for_automatic_opens_only(self):
        # The spread budget needs the live buffer: an automatic open hands it to
        # the gate, a manual dashboard open does not (the user judges the spread).
        sched = _make_scheduler(MagicMock())
        seen: list[object] = []

        class _Trading:
            async def can_open_intent(
                self,
                intent,
                *,
                allow_short=False,
                allow_reopen=False,
                buf=None,
                **gates,
            ):
                seen.append(buf)
                return True, "ok"

            async def open_from_intent(self, intent, buf, **kwargs):
                return object()

        buf = object()
        intent = SimpleNamespace(epic="E", direction="BUY")
        sched._settings.open_mode = "auto"
        await sched.open_epic_guarded(_Trading(), intent, buf)
        await sched.open_epic_guarded(_Trading(), intent, buf, manual=True)
        assert seen == [buf, None]

    async def test_book_arms_the_same_bet_gate_for_automatic_opens_only(self):
        # The same-bet gate needs the live curves and the pending signals: an
        # automatic open hands both to the gate, a manual open hands neither.
        sched = _make_scheduler(MagicMock())
        sched._signals.record("CC", "SELL", strategy="open_fade")
        seen: list[tuple[object, object]] = []

        class _Trading:
            async def can_open_intent(self, intent, *, price_buffer=None, **kwargs):
                seen.append((price_buffer, list(kwargs.get("pending", ()))))
                return True, "ok"

            async def open_from_intent(self, intent, buf, **kwargs):
                return object()

        intent = SimpleNamespace(epic="LCC", direction="SELL")
        sched._settings.open_mode = "auto"
        await sched.open_epic_guarded(_Trading(), intent, object())
        await sched.open_epic_guarded(_Trading(), intent, object(), manual=True)
        assert seen == [(sched._buffer, [("CC", "SELL")]), (None, [])]

    async def test_concurrent_same_epic_calls_are_serialised(self):
        sched = _make_scheduler(MagicMock())
        order: list[tuple[str, str]] = []
        release = asyncio.Event()

        class _Trading:
            def __init__(self, tag: str) -> None:
                self.tag = tag

            async def can_open_intent(
                self,
                intent,
                *,
                allow_short=False,
                allow_reopen=False,
                buf=None,
                **gates,
            ):
                order.append(("gate", self.tag))
                return True, "ok"

            async def open_from_intent(self, intent, buf, **kwargs):
                order.append(("open-start", self.tag))
                if self.tag == "A":
                    await release.wait()  # hold the lock until released
                order.append(("open-end", self.tag))
                return object()

        intent = SimpleNamespace(epic="E", direction="BUY")
        task_a = asyncio.create_task(
            sched.open_epic_guarded(_Trading("A"), intent, None)
        )
        await asyncio.sleep(0)  # let A acquire the lock and start its order
        task_b = asyncio.create_task(
            sched.open_epic_guarded(_Trading("B"), intent, None)
        )
        await asyncio.sleep(0)
        # B is blocked on the per-epic lock — its gate must not have run yet.
        assert ("gate", "B") not in order
        release.set()
        await asyncio.gather(task_a, task_b)
        # B's gate ran only after A's order fully completed (true serialisation).
        assert order.index(("open-end", "A")) < order.index(("gate", "B"))


class TestNotifyMode:
    """``OPEN_MODE=notify`` — the bot proposes the open instead of taking it.

    The intent must still be fully validated (the pre-open gates run exactly as
    in ``auto``), so the user is only ever notified about a market the bot could
    really have opened. What changes is the last step: no order, a signal.
    """

    @staticmethod
    def _notify_scheduler():
        sched = _make_scheduler(MagicMock())
        sched._settings.open_mode = "notify"
        sched._strategy = SimpleNamespace(name="open_momentum")
        return sched

    class _Trading:
        """Gate-passing trading stub that records any order it is asked for."""

        def __init__(self, allowed: bool = True) -> None:
            self.allowed = allowed
            self.ordered = False

        async def can_open_intent(
            self, intent, *, allow_short=False, allow_reopen=False, buf=None, **gates
        ):
            return self.allowed, "ok" if self.allowed else "Epic already open"

        async def open_from_intent(self, intent, buf, **kwargs):
            self.ordered = True
            return object()

    async def test_validated_intent_signals_instead_of_ordering(self):
        sched = self._notify_scheduler()
        trading = self._Trading()
        intent = SimpleNamespace(epic="E", direction="BUY", score=1.25)

        position, reason = await sched.open_epic_guarded(trading, intent, None)

        assert position is None
        assert reason == NOTIFY_REFUSAL
        assert trading.ordered is False  # no order was ever placed
        (signal,) = sched.signals.pending()
        assert (signal.epic, signal.direction) == ("E", "BUY")
        assert signal.strategy == "open_momentum"
        assert signal.score == 1.25

    async def test_a_refused_gate_raises_no_signal(self):
        # Never notify about a market the bot could not have opened anyway.
        sched = self._notify_scheduler()
        intent = SimpleNamespace(epic="E", direction="BUY", score=0.0)

        position, reason = await sched.open_epic_guarded(
            self._Trading(allowed=False), intent, None
        )

        assert position is None
        assert reason == "Epic already open"
        assert sched.signals.pending() == []

    async def test_manual_open_ignores_the_mode(self):
        # The dashboard buttons are the human decision itself — notify mode must
        # never turn a click into a notification.
        sched = self._notify_scheduler()
        trading = self._Trading()
        intent = SimpleNamespace(epic="E", direction="BUY", score=0.0)

        position, reason = await sched.open_epic_guarded(
            trading, intent, None, manual=True
        )

        assert position is not None and reason is None
        assert trading.ordered is True
        assert sched.signals.pending() == []

    async def test_auto_mode_opens_as_before(self):
        sched = _make_scheduler(MagicMock())
        sched._settings.open_mode = "auto"
        trading = self._Trading()
        intent = SimpleNamespace(epic="E", direction="BUY", score=0.0)

        position, reason = await sched.open_epic_guarded(trading, intent, None)

        assert position is not None and reason is None
        assert trading.ordered is True
        assert sched.signals.pending() == []

    async def test_blocked_auto_open_wins_over_notify(self):
        # A closed day proposes nothing either: the user has already decided.
        sched = self._notify_scheduler()
        sched._auto_open_enabled = False
        sched._auto_open_day = date.today()
        trading = self._Trading()
        intent = SimpleNamespace(epic="E", direction="BUY", score=0.0)

        position, reason = await sched.open_epic_guarded(trading, intent, None)

        assert position is None and reason == AUTO_OPEN_REFUSAL
        assert sched.signals.pending() == []

    def test_signal_price_is_the_close_out_side(self):
        last = SimpleNamespace(bid_close=100.0, spread=0.5)
        buf = SimpleNamespace(last=last)
        assert BotScheduler._signal_price("BUY", buf) == 100.0  # sell back at bid
        assert BotScheduler._signal_price("SELL", buf) == 100.5  # buy back at offer

    def test_signal_price_is_zero_without_a_candle(self):
        assert BotScheduler._signal_price("BUY", SimpleNamespace(last=None)) == 0.0


class TestValidateStrategySelection:
    """The ``.env`` selection is validated up front (single source of truth).

    A missing/empty or unknown name must raise a clear error naming every
    offending variable, so the bot and dashboard can tell the user to configure
    the ``.env`` file instead of failing deep in the pipeline.
    """

    def test_valid_selection_passes(self):
        settings = SimpleNamespace(
            open_strategy="open_projection",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=False,
            allow_recovery_revert=False,
            open_mode="auto",
        )
        validate_strategy_selection(settings)  # does not raise

    def test_missing_same_day_reopen_is_rejected(self):
        # The global re-open policy is required too: no code default, so a
        # missing .env line must fail startup instead of picking a policy.
        settings = SimpleNamespace(
            open_strategy="open_projection",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=None,
            allow_recovery_revert=False,
            open_mode="auto",
        )
        with pytest.raises(ValueError, match="ALLOW_SAME_DAY_REOPEN"):
            validate_strategy_selection(settings)

    def test_same_day_reopen_true_passes(self):
        settings = SimpleNamespace(
            open_strategy="open_projection",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=True,
            allow_recovery_revert=True,
            open_mode="auto",
        )
        validate_strategy_selection(settings)  # does not raise

    def test_missing_recovery_revert_is_rejected(self):
        # A rule that opens a position on its own must be stated explicitly.
        settings = SimpleNamespace(
            open_strategy="open_projection",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=False,
            allow_recovery_revert=None,
            open_mode="auto",
        )
        with pytest.raises(ValueError, match="ALLOW_RECOVERY_REVERT"):
            validate_strategy_selection(settings)

    def test_missing_open_mode_is_rejected(self):
        # Whether the bot may place an order on its own (auto) or only propose it
        # (notify) is as explicit as the policies above — no silent default.
        settings = SimpleNamespace(
            open_strategy="open_projection",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=False,
            allow_recovery_revert=False,
            open_mode="",
        )
        with pytest.raises(ValueError, match="OPEN_MODE"):
            validate_strategy_selection(settings)

    def test_unknown_open_mode_is_rejected(self):
        settings = SimpleNamespace(
            open_strategy="open_projection",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=False,
            allow_recovery_revert=False,
            open_mode="notifyy",
        )
        with pytest.raises(ValueError, match="OPEN_MODE"):
            validate_strategy_selection(settings)

    def test_notify_mode_passes(self):
        settings = SimpleNamespace(
            open_strategy="open_projection",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=False,
            allow_recovery_revert=False,
            open_mode="notify",
        )
        validate_strategy_selection(settings)  # does not raise

    def test_empty_selection_is_rejected(self):
        settings = SimpleNamespace(
            open_strategy="",
            stop_strategy="",
            close_zonestart="",
            close_zonemarge="",
            close_zonesecure="",
            close_zoneprofit="",
            allow_same_day_reopen=False,
            allow_recovery_revert=False,
            open_mode="auto",
        )
        with pytest.raises(ValueError) as exc:
            validate_strategy_selection(settings)
        message = str(exc.value)
        assert "OPEN_STRATEGY" in message
        assert "STOP_STRATEGY" in message
        assert "CLOSE_ZONESTART" in message
        assert "CLOSE_ZONEMARGE" in message
        assert "CLOSE_ZONESECURE" in message
        assert "CLOSE_ZONEPROFIT" in message

    def test_unknown_name_is_rejected(self):
        settings = SimpleNamespace(
            open_strategy="not_a_strategy",
            stop_strategy="stop_support",
            close_zonestart="hold",
            close_zonemarge="hold",
            close_zonesecure="hold",
            close_zoneprofit="trailing_ratchet",
            allow_same_day_reopen=False,
            allow_recovery_revert=False,
            open_mode="auto",
        )
        with pytest.raises(ValueError, match="OPEN_STRATEGY"):
            validate_strategy_selection(settings)


class TestLastScheduledFire:
    def test_daily_trigger_returns_todays_slot(self):
        trigger = CronTrigger(day_of_week="mon-fri", hour=7, minute=30, timezone=UTC)
        # A Friday at 09:00 — the 07:30 slot already passed today.
        now = datetime(2026, 6, 12, 9, 0, tzinfo=UTC)
        last = BotScheduler._last_scheduled_fire(trigger, now)
        assert last == datetime(2026, 6, 12, 7, 30, tzinfo=UTC)

    def test_daily_trigger_before_slot_returns_previous_day(self):
        trigger = CronTrigger(day_of_week="mon-fri", hour=7, minute=30, timezone=UTC)
        # A Friday at 06:00 — today's slot has not happened yet.
        now = datetime(2026, 6, 12, 6, 0, tzinfo=UTC)
        last = BotScheduler._last_scheduled_fire(trigger, now)
        # Previous weekday is Thursday the 11th.
        assert last == datetime(2026, 6, 11, 7, 30, tzinfo=UTC)

    def test_weekly_trigger_returns_last_friday(self):
        trigger = CronTrigger(day_of_week="fri", hour=18, minute=30, timezone=UTC)
        # Monday 2026-06-15 — last Friday slot was the 12th.
        now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
        last = BotScheduler._last_scheduled_fire(trigger, now)
        assert last == datetime(2026, 6, 12, 18, 30, tzinfo=UTC)


class TestAutoOpenSwitch:
    """The dashboard auto-open switch: block every automatic open for the day.

    It must stop the bot whatever the selected entry strategy, leave manual opens
    alone, survive a restart within the same day, and expire on its own once the
    day is over (the midnight job is user-toggleable and may never run).
    """

    async def test_enabled_by_default(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        assert scheduler.auto_open_enabled is True

    async def test_blocking_refuses_automatic_open(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        await scheduler.set_auto_open(False)
        gate_ran = False

        class _Trading:
            async def can_open_intent(
                self,
                intent,
                *,
                allow_short=False,
                allow_reopen=False,
                buf=None,
                **gates,
            ):
                nonlocal gate_ran
                gate_ran = True
                return True, "ok"

            async def open_from_intent(self, intent, buf, **kwargs):
                raise AssertionError("must not open while auto-open is blocked")

        intent = SimpleNamespace(epic="E", direction="BUY")
        position, reason = await scheduler.open_epic_guarded(_Trading(), intent, None)
        assert position is None
        assert reason == "Auto-open disabled for today"
        assert gate_ran is False  # refused before the gate, and before the lock

    async def test_blocking_refuses_short_intents_too(self, session_factory):
        # Direction-agnostic: a two-sided strategy's SELL is blocked as well.
        scheduler = _make_scheduler(session_factory)
        await scheduler.set_auto_open(False)

        class _Trading:
            async def can_open_intent(self, intent, **kwargs):
                raise AssertionError("must not reach the gate")

            async def open_from_intent(self, intent, buf, **kwargs):
                raise AssertionError("must not open")

        intent = SimpleNamespace(epic="E", direction="SELL")
        position, reason = await scheduler.open_epic_guarded(
            _Trading(), intent, None, allow_short=True
        )
        assert position is None
        assert reason == "Auto-open disabled for today"

    async def test_manual_open_bypasses_the_block(self, session_factory):
        # Blocking auto-open stops the bot, never the dashboard Buy/Sell buttons.
        scheduler = _make_scheduler(session_factory)
        await scheduler.set_auto_open(False)
        sentinel = object()

        class _Trading:
            async def can_open_intent(
                self,
                intent,
                *,
                allow_short=False,
                allow_reopen=False,
                buf=None,
                **gates,
            ):
                return True, "ok"

            async def open_from_intent(self, intent, buf, **kwargs):
                return sentinel

        intent = SimpleNamespace(epic="E", direction="BUY")
        position, reason = await scheduler.open_epic_guarded(
            _Trading(), intent, None, allow_reopen=True, manual=True
        )
        assert position is sentinel
        assert reason is None

    async def test_re_enabling_restores_automatic_opens(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        await scheduler.set_auto_open(False)
        await scheduler.set_auto_open(True)
        assert scheduler.auto_open_enabled is True

    async def test_block_expires_when_the_day_is_over(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        await scheduler.set_auto_open(False)
        # Simulate the calendar day rolling over while the process kept running.
        scheduler._auto_open_day = date.today() - timedelta(days=1)
        assert scheduler.auto_open_enabled is True
        assert scheduler._auto_open_day is None  # self-healed, not re-checked daily

    async def test_end_day_blocks_openings_then_closes_everything(
        self, session_factory, monkeypatch
    ):
        # The dashboard "End day" button: openings must be blocked BEFORE the book
        # is closed, so the analysis loop cannot reopen while it is being emptied.
        scheduler = _make_scheduler(session_factory)
        order: list[str] = []

        async def _close_all() -> int:
            order.append("close")
            assert scheduler.auto_open_enabled is False
            return 4

        monkeypatch.setattr(scheduler, "_reconcile_pnl", AsyncMock())
        monkeypatch.setattr(
            scheduler,
            "_build_trade_config",
            lambda: SimpleNamespace(),
        )
        monkeypatch.setattr(
            "src.core.scheduler.TradingService",
            lambda *a, **k: SimpleNamespace(close_all_positions=_close_all),
        )
        original_set = scheduler.set_auto_open

        async def _tracked(enabled: bool) -> None:
            order.append(f"auto_open={enabled}")
            await original_set(enabled)

        monkeypatch.setattr(scheduler, "set_auto_open", _tracked)

        closed = await scheduler.end_day()

        assert closed == 4
        assert order == ["auto_open=False", "close"]
        assert scheduler.auto_open_enabled is False

    async def test_choice_is_persisted(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        await scheduler.set_auto_open(False)

        async with session_factory() as session:
            pref = await session.get(JobPreference, "auto_open")
        assert pref is not None
        assert pref.auto is False

    async def test_same_day_block_is_restored_on_startup(self, session_factory):
        async with session_factory() as session:
            session.add(
                JobPreference(
                    action="auto_open", auto=False, updated_at=datetime.now(UTC)
                )
            )
            await session.commit()

        scheduler = _make_scheduler(session_factory)
        scheduler.start()
        try:
            await scheduler.load_job_preferences()
            assert scheduler.auto_open_enabled is False
        finally:
            scheduler.stop()

    async def test_stale_block_is_ignored_on_startup(self, session_factory):
        # A block set yesterday must not silently carry into today's session.
        async with session_factory() as session:
            session.add(
                JobPreference(
                    action="auto_open",
                    auto=False,
                    updated_at=datetime.now(UTC) - timedelta(days=3),
                )
            )
            await session.commit()

        scheduler = _make_scheduler(session_factory)
        scheduler.start()
        try:
            await scheduler.load_job_preferences()
            assert scheduler.auto_open_enabled is True
        finally:
            scheduler.stop()

    async def test_per_epic_intent_blocked_is_logged(
        self, session_factory, monkeypatch, caplog
    ):
        # A per-epic strategy signals a BUY while the day is closed: nothing must
        # open, and the log must say the switch (not a market gate) stopped it.
        scheduler = _make_scheduler(session_factory)
        # Minimal per-epic strategy stub (cross_epic_selection False) that always
        # signals a BUY — the point is the switch, not any real strategy's logic.
        scheduler._strategy = SimpleNamespace(
            cross_epic_selection=False,
            warmup=1,
            name="stub",
            evaluate=MagicMock(
                return_value=EntryIntent(epic="E", direction="BUY", score=1.0)
            ),
        )
        scheduler._close_profile_obj = MagicMock()
        buf = MagicMock()
        buf.__len__ = MagicMock(return_value=1)
        scheduler._buffer = MagicMock()
        scheduler._buffer.get = MagicMock(return_value=buf)
        trading_stub = MagicMock()
        trading_stub.can_open_intent = AsyncMock(
            side_effect=AssertionError("must not reach the gate")
        )
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )
        await scheduler.set_auto_open(False)

        with caplog.at_level(logging.INFO, logger="src.core.scheduler"):
            await scheduler._evaluate_epic("E", MagicMock())

        assert any(
            "Auto-open blocked — skipped BUY on E" in r.getMessage()
            for r in caplog.records
        )

    async def test_rolling_selection_skips_scoring_when_blocked(
        self, session_factory, monkeypatch
    ):
        # A cross-epic ranker must not even score the universe while blocked.
        scheduler = _make_scheduler(session_factory)
        scheduler._strategy = OpenRanking()
        scheduler._strategy.evaluate = MagicMock(
            side_effect=AssertionError("must not score while auto-open is blocked")
        )
        scheduler._tradable_epics = ["E0", "E1"]
        await scheduler.set_auto_open(False)

        await scheduler._select_and_open()  # no-op, no exception


class TestRecordJobRun:
    async def test_creates_row_when_absent(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        await scheduler._record_job_run("daily_summary")

        async with session_factory() as session:
            pref = await session.get(JobPreference, "daily_summary")
        assert pref is not None
        assert pref.last_run_at is not None
        # A run-only record defaults to manual mode.
        assert pref.auto is False

    async def test_updates_existing_row_preserving_mode(self, session_factory):
        async with session_factory() as session:
            session.add(
                JobPreference(
                    action="daily_summary",
                    auto=True,
                    updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                    last_run_at=None,
                )
            )
            await session.commit()

        scheduler = _make_scheduler(session_factory)
        await scheduler._record_job_run("daily_summary")

        async with session_factory() as session:
            pref = await session.get(JobPreference, "daily_summary")
        assert pref.last_run_at is not None
        # The user's automatic preference must not be clobbered by a run stamp.
        assert pref.auto is True


class TestDailyStartupJobs:
    """Daily maintenance runs once a day on startup, not on a nightly cron.

    ``daily_reset`` and ``dump_and_purge_candles`` have no cron trigger anymore:
    they fire as one-shot startup jobs guarded by the ``last_run_at`` stamp, so
    restarting the server repeatedly runs them exactly once per calendar day.
    """

    async def test_registered_as_startup_date_jobs(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        scheduler.start()
        try:
            # No recurring cron for either action…
            assert scheduler._scheduler.get_job("daily_reset") is None
            assert scheduler._scheduler.get_job("dump_and_purge_candles") is None
            # …but a one-shot startup job for each, left active (never paused).
            for job_id in ("startup_daily_reset", "startup_candle_purge"):
                job = scheduler._scheduler.get_job(job_id)
                assert job is not None
                assert job.next_run_time is not None
        finally:
            scheduler.stop()

    async def test_runs_when_never_run(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        stub = AsyncMock()
        await scheduler._run_once_today("daily_reset", stub)
        stub.assert_awaited_once()

    async def test_skips_when_already_run_today(self, session_factory):
        async with session_factory() as session:
            session.add(
                JobPreference(
                    action="daily_reset",
                    auto=False,
                    updated_at=datetime.now(UTC),
                    last_run_at=datetime.now(UTC),
                )
            )
            await session.commit()

        scheduler = _make_scheduler(session_factory)
        stub = AsyncMock()
        await scheduler._run_once_today("daily_reset", stub)
        stub.assert_not_awaited()

    async def test_runs_again_the_next_day(self, session_factory):
        async with session_factory() as session:
            session.add(
                JobPreference(
                    action="dump_and_purge_candles",
                    auto=False,
                    updated_at=datetime.now(UTC),
                    last_run_at=datetime.now(UTC) - timedelta(days=1),
                )
            )
            await session.commit()

        scheduler = _make_scheduler(session_factory)
        stub = AsyncMock()
        await scheduler._run_once_today("dump_and_purge_candles", stub)
        stub.assert_awaited_once()

    async def test_failure_leaves_the_day_unstamped(self, session_factory):
        """A failed pass records nothing, so the next restart retries it."""
        scheduler = _make_scheduler(session_factory)
        stub = AsyncMock(side_effect=RuntimeError("boom"))
        await scheduler._run_once_today("daily_reset", stub)

        async with session_factory() as session:
            assert await session.get(JobPreference, "daily_reset") is None

    async def test_daily_reset_reloads_todays_candles(self, session_factory):
        """The buffer is cleared, then refilled from the DB — no blind restart."""
        scheduler = _make_scheduler(session_factory)
        scheduler._tradable_epics = ["CS.D.EURUSD.CFD.IP"]
        scheduler._rehydrate_buffer = AsyncMock()

        await scheduler._daily_reset()

        scheduler._buffer.clear.assert_called_once()
        scheduler._rehydrate_buffer.assert_awaited_once_with(["CS.D.EURUSD.CFD.IP"])
        async with session_factory() as session:
            pref = await session.get(JobPreference, "daily_reset")
        assert pref is not None and pref.last_run_at is not None


class TestRunCatchUp:
    async def test_replays_missed_auto_job(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        scheduler.start()
        try:
            # Enable one eligible job (automatic mode) and stub its trigger so the
            # real job body does not run.
            job = scheduler._scheduler.get_job("refresh_epic_list")
            job.resume()
            stub = AsyncMock()
            scheduler.trigger_refresh_epic_list = stub

            # Last run a week ago → the most recent slot was missed.
            async with session_factory() as session:
                session.add(
                    JobPreference(
                        action="refresh_epic_list",
                        auto=True,
                        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                        last_run_at=datetime.now(UTC) - timedelta(days=7),
                    )
                )
                await session.commit()

            await scheduler.run_catch_up()
            stub.assert_awaited_once()
        finally:
            scheduler.stop()

    async def test_skips_recently_run_job(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        scheduler.start()
        try:
            job = scheduler._scheduler.get_job("refresh_epic_list")
            job.resume()
            stub = AsyncMock()
            scheduler.trigger_refresh_epic_list = stub

            # Ran just now → no missed slot.
            async with session_factory() as session:
                session.add(
                    JobPreference(
                        action="refresh_epic_list",
                        auto=True,
                        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                        last_run_at=datetime.now(UTC),
                    )
                )
                await session.commit()

            await scheduler.run_catch_up()
            stub.assert_not_awaited()
        finally:
            scheduler.stop()

    async def test_skips_manual_job(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        scheduler.start()
        try:
            # Leave refresh_epic_list paused (manual mode — the startup default).
            stub = AsyncMock()
            scheduler.trigger_refresh_epic_list = stub

            async with session_factory() as session:
                session.add(
                    JobPreference(
                        action="refresh_epic_list",
                        auto=False,
                        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                        last_run_at=datetime.now(UTC) - timedelta(days=7),
                    )
                )
                await session.commit()

            await scheduler.run_catch_up()
            # A disabled job is never silently run, even though its slot passed.
            stub.assert_not_awaited()
        finally:
            scheduler.stop()


def intent_strategy_emits_shorts(scheduler) -> bool:
    """What the selector must forward as ``allow_short`` for this strategy."""
    return getattr(scheduler._strategy, "emits_shorts", False)


def _candle(ts: datetime, bid: float = 1.0) -> Candle:
    """A minimal spread-less candle stamped at ``ts``, flat at ``bid``.

    ``bid`` shapes the curve the recovery-revert filter reads; the freshness tests
    only care about ``ts`` and leave it at its default.
    """
    return Candle(
        timestamp=ts,
        bid_open=bid,
        bid_close=bid,
        bid_high=bid,
        bid_low=bid,
        offer_open=bid,
        offer_close=bid,
        offer_high=bid,
        offer_low=bid,
    )


class TestTradedTodayEpics:
    """The rolling ranker's one-opening-per-epic-per-day diversity rule."""

    async def test_returns_epics_opened_today_any_state(self, session_factory):
        async with session_factory() as session:
            session.add_all(
                [
                    Position(
                        epic="A",
                        epic_name="A",
                        date=date.today(),
                        state=PositionState.CLOSE,
                    ),
                    Position(
                        epic="B",
                        epic_name="B",
                        date=date.today(),
                        state=PositionState.OPEN,
                    ),
                    Position(
                        epic="C",
                        epic_name="C",
                        date=date.today() - timedelta(days=1),
                        state=PositionState.CLOSE,
                    ),
                ]
            )
            await session.commit()

        async with session_factory() as session:
            traded = await BotScheduler._traded_today_epics(session)

        # A closed today and B open today are "used"; C (yesterday) is free again.
        assert traded == {"A", "B"}


class TestRollingParticipationGate:
    """The rolling ranker refuses to crown a winner from a thin, half-cold pool.

    Guards against "false tournaments" (e.g. just after a mid-session restart):
    a winner is only declared once more than ``min_participation_ratio`` of the
    livestreamed tradable universe has warmed up.
    """

    @staticmethod
    def _warm_up(scheduler: BotScheduler, epic: str, count: int) -> None:
        """Push ``count`` monotonically-stamped candles onto ``epic``'s buffer."""
        base = datetime.now(UTC) - timedelta(minutes=count)
        for i in range(count):
            scheduler._buffer.add_candle(epic, _candle(base + timedelta(minutes=i)))

    def _ranker_scheduler(self, session_factory):
        streaming = MagicMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        scheduler._strategy = OpenRanking()
        scheduler._tradable_epics = [f"E{i}" for i in range(10)]
        # Spy on scoring: it must run only once the participation gate passes.
        scheduler._strategy.evaluate = MagicMock(return_value=None)
        return scheduler

    async def test_thin_pool_skips_tournament(self, session_factory):
        scheduler = self._ranker_scheduler(session_factory)
        warmup = scheduler._strategy.warmup
        # Only 4 of 10 warmed up (40% <= 50%) — the tournament must be skipped.
        for i in range(4):
            self._warm_up(scheduler, f"E{i}", warmup)

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_full_pool_runs_tournament(self, session_factory):
        scheduler = self._ranker_scheduler(session_factory)
        warmup = scheduler._strategy.warmup
        # 6 of 10 warmed up (60% > 50%) — scoring proceeds over the ready epics.
        for i in range(6):
            self._warm_up(scheduler, f"E{i}", warmup)

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 6


class TestWalletBoundedRollingSelect:
    """A wallet-bounded ranker (``open_saferanking``) opens epics until the
    spendable balance can no longer cover another margin, rather than holding a
    single rolling position.
    """

    def _ranker_scheduler(self, session_factory, monkeypatch, available, *, margin):
        """Scheduler with a warmed-up wallet-bounded ranker and stubbed opens.

        Every epic scores a BUY (descending so the order is deterministic) and
        costs ``margin`` euros; ``available`` is what the account reports (or
        ``None`` when unreadable). Returns ``(scheduler, opened)`` where ``opened``
        collects the epics the (stubbed) open path accepted.
        """
        streaming = MagicMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        scheduler._strategy = OpenSafeRanking()
        # Skip building a real close profile from the MagicMock settings.
        scheduler._close_profile_obj = MagicMock()
        epics = [f"E{i}" for i in range(5)]
        scheduler._tradable_epics = epics

        # Warm every epic so the participation gate passes.
        warmup = scheduler._strategy.warmup
        base = datetime.now(UTC) - timedelta(minutes=warmup)
        for e in epics:
            for i in range(warmup):
                scheduler._buffer.add_candle(e, _candle(base + timedelta(minutes=i)))

        # Deterministic descending ranking: E0 > E1 > ... so opens follow order.
        scores = {e: float(len(epics) - i) for i, e in enumerate(epics)}
        scheduler._strategy.evaluate = MagicMock(
            side_effect=lambda epic, buf: EntryIntent(
                epic=epic, direction="BUY", score=scores[epic]
            )
        )

        scheduler._tradable_markets = [
            SimpleNamespace(epic=e, funds_needed=margin) for e in epics
        ]
        scheduler._account_available_funds = AsyncMock(return_value=available)

        # Stub the guarded open so nothing touches IG; record what was opened.
        opened: list[str] = []

        async def _open(trading, intent, buf, *, allow_short=False, **kwargs):
            # ``allow_short`` mirrors the real signature: the selector
            # forwards the strategy's ``emits_shorts`` flag down to the gate.
            assert allow_short == intent_strategy_emits_shorts(scheduler)
            opened.append(intent.epic)
            position = Position(
                epic=intent.epic,
                epic_name=intent.epic,
                date=date.today(),
                state=PositionState.OPEN,
                level_open=1.0,
            )
            return position, None

        scheduler.open_epic_guarded = AsyncMock(side_effect=_open)

        # Let every intent through the shared risk gates.
        trading_stub = MagicMock()
        trading_stub.can_open_intent = AsyncMock(return_value=(True, None))
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )
        return scheduler, opened

    async def test_opens_until_wallet_is_exhausted(self, session_factory, monkeypatch):
        # 450€ spendable (500 − 10% reserve) at 100€/margin → exactly 4 opens,
        # not the single position a count-bounded ranker would hold.
        scheduler, opened = self._ranker_scheduler(
            session_factory, monkeypatch, available=500.0, margin=100.0
        )

        await scheduler._select_and_open()

        assert opened == ["E0", "E1", "E2", "E3"]

    async def test_unknown_balance_falls_back_to_count_cap(
        self, session_factory, monkeypatch
    ):
        # Balance unreadable → cannot size the wallet, so fall back to the count
        # target (concurrent_positions = 1): a hiccup must not dump the ranking.
        scheduler, opened = self._ranker_scheduler(
            session_factory, monkeypatch, available=None, margin=100.0
        )

        await scheduler._select_and_open()

        assert opened == ["E0"]

    async def test_all_candidates_blocked_logs_wanted_to_open(
        self, session_factory, monkeypatch, caplog
    ):
        # The tournament ranks 5 BUY candidates and has funds, but the base open
        # gates reject every one: nothing opens. Instead of a silent no-op the
        # selector must surface the "wanted to open but no candidate passed the
        # base checks" decision and report the remaining openable pool for today.
        scheduler, opened = self._ranker_scheduler(
            session_factory, monkeypatch, available=500.0, margin=100.0
        )
        # Base/elementary open gate refuses every intent (e.g. market closed).
        monkeypatch.setattr(
            "src.core.scheduler.TradingService",
            lambda *a, **k: SimpleNamespace(
                can_open_intent=AsyncMock(return_value=(False, "market closed"))
            ),
        )

        with caplog.at_level(logging.WARNING, logger="src.core.scheduler"):
            await scheduler._select_and_open()

        assert opened == []
        hits = [
            r.getMessage()
            for r in caplog.records
            if "wanted to open but no candidate passed the base checks"
            in r.getMessage()
        ]
        assert hits, "expected the 'wanted to open' warning"
        # 5 warmed-up untraded epics, all base-gate-blocked, none opened → 5 ranked,
        # 5 blocked by base gates, and all 5 still available to open today.
        assert "5 ranked" in hits[0]
        assert "5 blocked by base gates" in hits[0]
        assert "5 epic(s) still available to open today" in hits[0]


class TestMinutesSinceLastOpen:
    """The open-cooldown clock: minutes since today's most recent open."""

    async def test_none_when_nothing_opened_today(self, session_factory):
        async with session_factory() as session:
            assert await BotScheduler._minutes_since_last_open(session) is None

    async def test_uses_latest_time_open_today(self, session_factory):
        now = datetime.now(UTC)
        async with session_factory() as session:
            session.add_all(
                [
                    Position(
                        epic="A",
                        epic_name="A",
                        date=date.today(),
                        state=PositionState.CLOSE,
                        time_open=(now - timedelta(minutes=30)).time(),
                    ),
                    Position(
                        epic="B",
                        epic_name="B",
                        date=date.today(),
                        state=PositionState.OPEN,
                        time_open=(now - timedelta(minutes=5)).time(),
                    ),
                ]
            )
            await session.commit()
        async with session_factory() as session:
            mins = await BotScheduler._minutes_since_last_open(session)
        # The most recent open (B, 5 min ago) drives the clock, not the older A.
        assert mins is not None
        assert 4.0 < mins < 6.0


class TestOpenAllIncreaseSelection:
    """The paced, re-openable wallet-bounded selection knobs, end-to-end.

    Covers the behaviours ``open_allincrease`` relies on: the ≥10-minute open
    cooldown, one open per pass when a cooldown is set, and the GLOBAL
    ``ALLOW_SAME_DAY_REOPEN`` policy driving the ``_traded_today`` filter (the
    policy lives in ``.env``, not on the strategy, so both values are covered).
    """

    def _scheduler(
        self,
        session_factory,
        monkeypatch,
        *,
        available=1000.0,
        margin=100.0,
        allow_same_day_reopen=True,
    ):
        streaming = MagicMock()
        scheduler = _streaming_scheduler(
            session_factory, streaming, allow_same_day_reopen=allow_same_day_reopen
        )
        scheduler._strategy = OpenAllIncrease()
        scheduler._close_profile_obj = MagicMock()
        epics = [f"E{i}" for i in range(5)]
        scheduler._tradable_epics = epics

        warmup = scheduler._strategy.warmup
        base = datetime.now(UTC) - timedelta(minutes=warmup)
        for e in epics:
            for i in range(warmup):
                scheduler._buffer.add_candle(e, _candle(base + timedelta(minutes=i)))

        # Deterministic descending ranking: E0 > E1 > ... so opens follow order.
        scores = {e: float(len(epics) - i) for i, e in enumerate(epics)}
        scheduler._strategy.evaluate = MagicMock(
            side_effect=lambda epic, buf: EntryIntent(
                epic=epic, direction="BUY", score=scores[epic]
            )
        )
        scheduler._tradable_markets = [
            SimpleNamespace(epic=e, funds_needed=margin) for e in epics
        ]
        scheduler._account_available_funds = AsyncMock(return_value=available)

        opened: list[str] = []

        async def _open(trading, intent, buf, *, allow_short=False, **kwargs):
            # ``allow_short`` mirrors the real signature: the selector
            # forwards the strategy's ``emits_shorts`` flag down to the gate.
            assert allow_short == intent_strategy_emits_shorts(scheduler)
            opened.append(intent.epic)
            position = Position(
                epic=intent.epic,
                epic_name=intent.epic,
                date=date.today(),
                state=PositionState.OPEN,
                level_open=1.0,
            )
            return position, None

        scheduler.open_epic_guarded = AsyncMock(side_effect=_open)

        trading_stub = MagicMock()
        trading_stub.can_open_intent = AsyncMock(return_value=(True, None))
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )
        return scheduler, opened

    async def test_opens_only_one_per_pass_despite_wallet_room(
        self, session_factory, monkeypatch
    ):
        # Wallet covers all 5 (1000€ − 10% = 900€ at 100€/margin), but the 10-min
        # cooldown caps the pass to a single open — the best-ranked epic.
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        await scheduler._select_and_open()
        assert opened == ["E0"]

    async def test_cooldown_blocks_when_recent_open(self, session_factory, monkeypatch):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        # A position opened 3 min ago (< 10) — the whole pass must be skipped.
        async with session_factory() as session:
            session.add(
                Position(
                    epic="X",
                    epic_name="X",
                    date=date.today(),
                    state=PositionState.OPEN,
                    time_open=(datetime.now(UTC) - timedelta(minutes=3)).time(),
                )
            )
            await session.commit()
        await scheduler._select_and_open()
        assert opened == []

    async def test_cooldown_elapsed_allows_one_open(self, session_factory, monkeypatch):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        # Last open was 15 min ago (≥ 10) — the cooldown has elapsed, one opens.
        async with session_factory() as session:
            session.add(
                Position(
                    epic="X",
                    epic_name="X",
                    date=date.today(),
                    state=PositionState.CLOSE,
                    time_open=(datetime.now(UTC) - timedelta(minutes=15)).time(),
                )
            )
            await session.commit()
        await scheduler._select_and_open()
        assert opened == ["E0"]

    async def _seed_closed_e0(self, session_factory) -> None:
        """E0 was opened earlier today and has since closed (cooldown elapsed)."""
        async with session_factory() as session:
            session.add(
                Position(
                    epic="E0",
                    epic_name="E0",
                    date=date.today(),
                    state=PositionState.CLOSE,
                    time_open=(datetime.now(UTC) - timedelta(minutes=20)).time(),
                )
            )
            await session.commit()

    async def test_same_day_reopen_keeps_already_traded_epic(
        self, session_factory, monkeypatch
    ):
        # ALLOW_SAME_DAY_REOPEN=true: E0 stays a candidate and, being top-ranked,
        # is re-opened the same day.
        scheduler, opened = self._scheduler(
            session_factory, monkeypatch, allow_same_day_reopen=True
        )
        await self._seed_closed_e0(session_factory)
        await scheduler._select_and_open()
        assert opened == ["E0"]

    async def test_policy_off_skips_already_traded_epic(
        self, session_factory, monkeypatch
    ):
        # ALLOW_SAME_DAY_REOPEN=false: the same top-ranked E0 is dropped from the
        # candidate set for the rest of the day, so the selector falls to E1.
        scheduler, opened = self._scheduler(
            session_factory, monkeypatch, allow_same_day_reopen=False
        )
        await self._seed_closed_e0(session_factory)
        await scheduler._select_and_open()
        assert opened == ["E1"]


def _streaming_scheduler(session_factory, streaming, *, allow_same_day_reopen=True):
    """Scheduler wired with a real PriceBuffer and the given streaming stub.

    ``allow_same_day_reopen`` is the global ``.env`` policy the rolling selector
    reads (a real boolean, not a MagicMock attribute, so the filter is exercised).
    """
    settings = MagicMock()
    settings.strategy_hour_close = 17
    settings.streaming_stale_seconds = 180
    settings.allow_same_day_reopen = allow_same_day_reopen
    settings.allow_recovery_revert = False  # opt-in policy, off unless tested
    return BotScheduler(
        settings=settings,
        client=MagicMock(),
        buffer=PriceBuffer(),
        market_data=MagicMock(),
        recorder=MagicMock(),
        epics=[],
        session_factory=session_factory,
        candle_store=MagicMock(),
        streaming=streaming,
    )


async def _add_open(session_factory, epic: str) -> None:
    async with session_factory() as session:
        session.add(
            Position(
                epic=epic, epic_name=epic, date=date.today(), state=PositionState.OPEN
            )
        )
        await session.commit()


class TestOpenEpicFeedWatchdog:
    """An open position's epic must always keep a live feed."""

    async def test_fresh_feed_is_left_alone(self, session_factory):
        streaming = MagicMock()
        streaming.is_connected = True
        streaming.subscribed_epics = ["A"]
        streaming.resubscribe = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        await _add_open(session_factory, "A")
        scheduler._buffer.add_candle("A", _candle(datetime.now(UTC)))

        await scheduler._ensure_open_epics_streamed()

        streaming.resubscribe.assert_not_awaited()

    async def test_stale_feed_is_resubscribed(self, session_factory):
        streaming = MagicMock()
        streaming.is_connected = True
        streaming.subscribed_epics = ["A"]
        streaming.resubscribe = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        await _add_open(session_factory, "A")
        stale = datetime.now(UTC) - timedelta(seconds=600)
        scheduler._buffer.add_candle("A", _candle(stale))

        await scheduler._ensure_open_epics_streamed()

        streaming.resubscribe.assert_awaited_once_with("A")

    async def test_missing_from_feed_is_resubscribed(self, session_factory):
        streaming = MagicMock()
        streaming.is_connected = True
        streaming.subscribed_epics = []  # open epic dropped off the feed entirely
        streaming.resubscribe = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        await _add_open(session_factory, "A")

        await scheduler._ensure_open_epics_streamed()

        streaming.resubscribe.assert_awaited_once_with("A")

    async def test_just_opened_without_candle_is_left_alone(self, session_factory):
        streaming = MagicMock()
        streaming.is_connected = True
        streaming.subscribed_epics = ["A"]  # subscribed, no candle printed yet
        streaming.resubscribe = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        await _add_open(session_factory, "A")

        await scheduler._ensure_open_epics_streamed()

        streaming.resubscribe.assert_not_awaited()

    async def test_noop_when_disconnected(self, session_factory):
        streaming = MagicMock()
        streaming.is_connected = False
        streaming.resubscribe = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        await _add_open(session_factory, "A")

        await scheduler._ensure_open_epics_streamed()

        streaming.resubscribe.assert_not_awaited()


class TestStreamingHealthCheck:
    """Always-on 24/7 watchdog: reconnect a dead session, else repair per-epic feeds."""

    async def test_forces_reconnect_when_session_down(self, session_factory):
        streaming = MagicMock()
        streaming.is_connected = False
        streaming.ensure_connected = AsyncMock()
        streaming.resubscribe = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)

        await scheduler._streaming_health_check()

        streaming.ensure_connected.assert_awaited_once()
        # Per-epic repair is skipped while the session is down.
        streaming.resubscribe.assert_not_awaited()

    async def test_repairs_stale_feed_when_connected(self, session_factory):
        streaming = MagicMock()
        streaming.is_connected = True
        streaming.subscribed_epics = ["A"]
        streaming.ensure_connected = AsyncMock()
        streaming.resubscribe = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        await _add_open(session_factory, "A")
        stale = datetime.now(UTC) - timedelta(seconds=600)
        scheduler._buffer.add_candle("A", _candle(stale))

        await scheduler._streaming_health_check()

        # Session is up: no reconnect, but the stalled open-epic feed is resubscribed.
        streaming.ensure_connected.assert_not_awaited()
        streaming.resubscribe.assert_awaited_once_with("A")

    async def test_noop_when_streaming_disabled(self, session_factory):
        scheduler = _make_scheduler(session_factory)  # streaming=None
        await scheduler._streaming_health_check()  # must not raise

    async def test_reports_a_host_suspend(self, session_factory, caplog):
        scheduler = _make_scheduler(session_factory)
        scheduler._suspend_watch = MagicMock(check=MagicMock(return_value=234.0))

        with caplog.at_level("WARNING", logger="src.core.scheduler"):
            await scheduler._streaming_health_check()

        assert "Host was suspended for 3m54s" in caplog.text

    async def test_silent_when_the_host_did_not_sleep(self, session_factory, caplog):
        scheduler = _make_scheduler(session_factory)
        scheduler._suspend_watch = MagicMock(check=MagicMock(return_value=0.0))

        with caplog.at_level("WARNING", logger="src.core.scheduler"):
            await scheduler._streaming_health_check()

        assert "suspended" not in caplog.text


class TestCatchUpAfterSuspend:
    """Fixed-time slots swallowed by a host suspend are replayed once online."""

    @staticmethod
    def _scheduler(session_factory, *, connected: bool, frozen: float):
        streaming = MagicMock()
        streaming.is_connected = connected
        streaming.subscribed_epics = []
        streaming.ensure_connected = AsyncMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        scheduler._suspend_watch = MagicMock(check=MagicMock(return_value=frozen))
        scheduler.run_catch_up = AsyncMock()
        return scheduler

    async def test_replays_once_the_feed_is_back(self, session_factory):
        scheduler = self._scheduler(session_factory, connected=True, frozen=900.0)

        await scheduler._streaming_health_check()
        await scheduler._catch_up_task

        scheduler.run_catch_up.assert_awaited_once()

    async def test_waits_while_the_network_is_down(self, session_factory):
        # A DarkWake: the process thaws without DNS. Replaying now would only
        # fail and the slot would stay lost.
        scheduler = self._scheduler(session_factory, connected=False, frozen=900.0)

        await scheduler._streaming_health_check()
        scheduler.run_catch_up.assert_not_awaited()

        # Next minute, the feed is back and nothing new was suspended.
        scheduler._streaming.is_connected = True
        scheduler._suspend_watch.check.return_value = 0.0
        await scheduler._streaming_health_check()
        await scheduler._catch_up_task

        scheduler.run_catch_up.assert_awaited_once()

    async def test_no_replay_without_a_suspend(self, session_factory):
        scheduler = self._scheduler(session_factory, connected=True, frozen=0.0)

        await scheduler._streaming_health_check()

        scheduler.run_catch_up.assert_not_awaited()


class TestEpicRefreshSingleFlight:
    """Two discoveries at once tripped IG's allowance and blocked every call."""

    async def test_second_refresh_is_not_started_while_one_runs(self, session_factory):
        scheduler = _make_scheduler(session_factory)
        release = asyncio.Event()
        calls = 0

        async def _discover():
            nonlocal calls
            calls += 1
            await release.wait()
            return []

        scheduler._scanner.get_tradeable_epics = _discover

        first = asyncio.create_task(scheduler._refresh_epic_list())
        await asyncio.sleep(0)  # let it take the lock and start the discovery
        await scheduler._refresh_epic_list()  # catch-up + startup job overlap
        release.set()
        await first

        assert calls == 1


class TestSyncTimestamp:
    """The dashboard "as of" stamp only moves when IG's list was really read."""

    @staticmethod
    def _stub(monkeypatch, *, failed: bool) -> None:
        trading_stub = MagicMock()
        trading_stub.sync_open_positions = AsyncMock(return_value={})
        trading_stub.sync_fetch_failed = failed
        trading_stub.reconciled_closed = []
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )

    async def test_failed_fetch_keeps_the_previous_stamp(
        self, session_factory, monkeypatch
    ):
        scheduler = _make_scheduler(session_factory)
        self._stub(monkeypatch, failed=True)

        await scheduler._sync_positions()

        assert scheduler.positions_synced_at is None

    async def test_successful_sync_stamps_now(self, session_factory, monkeypatch):
        scheduler = _make_scheduler(session_factory)
        self._stub(monkeypatch, failed=False)

        await scheduler._sync_positions()

        assert scheduler.positions_synced_at is not None


def _market(epic: str, status: str = "TRADEABLE") -> SimpleNamespace:
    """A minimal MarketInfo stand-in for the scanner mocks."""
    return SimpleNamespace(
        epic=epic,
        instrument_type="CURRENCIES",
        spread_ratio=1.0,
        status=status,
        bid=1.0,
    )


def _tier_market(epic: str, risk: float | None, spread: float = 0.001) -> MarketInfo:
    """A MarketInfo priced at ``risk`` euros per stop-out, for the tier selection."""
    return MarketInfo(
        epic=epic,
        name=epic,
        bid=1.0,
        offer=1.0,
        spread_ratio=spread,
        dealing_enabled=True,
        status="TRADEABLE",
        instrument_type="CURRENCIES",
        stop_loss_eur=risk,
    )


def _tier_scheduler(
    session_factory, streaming, cap: int = 2, follow: int = 0
) -> BotScheduler:
    """A scheduler with the risk-tier epic selection enabled and a small cap.

    ``follow`` is ``epic_follow_closed_max`` — kept at 0 by default so the tier
    tests below read the ladder alone; the follow-up slots have their own class.
    """
    settings = MagicMock()
    settings.strategy_hour_close = 17
    settings.streaming_max_epics = cap
    settings.epic_risk_tiers_enabled = True
    settings.epic_risk_tier_bounds = [0.0, 30.0, 100.0, 200.0, 600.0]
    settings.epic_follow_closed_max = follow
    return BotScheduler(
        settings=settings,
        client=MagicMock(),
        buffer=MagicMock(),
        market_data=MagicMock(),
        recorder=MagicMock(),
        epics=["SMALL1", "SMALL2", "BIG1", "BIG2"],
        session_factory=session_factory,
        candle_store=MagicMock(),
        streaming=streaming,
    )


async def _add_closed(
    session_factory, epic: str, euro: float, closed_at: time | None = None
) -> None:
    """Bank ``euro`` on today's realised P&L via one closed position."""
    async with session_factory() as session:
        session.add(
            Position(
                epic=epic,
                epic_name=epic,
                date=date.today(),
                state=PositionState.CLOSE,
                euro=Decimal(str(euro)),
                time_close=closed_at,
            )
        )
        await session.commit()


class TestRiskTierEpicSelection:
    """The watched universe climbs the euro ladder with the day's banked P&L."""

    def _wire(self, scheduler, markets):
        scheduler._scanner.get_all_market_infos = AsyncMock(return_value=markets)
        scheduler._scanner.select_tradable = MagicMock(return_value=markets)
        scheduler._scanner.get_non_tradable_reasons = MagicMock(return_value={})
        scheduler._persist_epic_enrichment = AsyncMock()
        scheduler._persist_tradable_flags = AsyncMock()

    async def test_flat_day_watches_the_small_markets(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming)
        self._wire(
            scheduler,
            [
                _tier_market("SMALL1", 10.0),
                _tier_market("SMALL2", 20.0),
                _tier_market("BIG1", 150.0),
                _tier_market("BIG2", 400.0),
            ],
        )

        await scheduler._refresh_tradable_epics()

        assert sorted(scheduler._tradable_epics) == ["SMALL1", "SMALL2"]
        assert scheduler._risk_tier.index == 0
        # The dropped epics are labelled with the tier that dropped them, not
        # with the generic streaming cap.
        reasons = scheduler._persist_tradable_flags.await_args.args[1]
        assert reasons["BIG1"] == "risk_tier_0-30€"

    async def test_banked_gains_unlock_the_next_tier(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming)
        self._wire(
            scheduler,
            [
                _tier_market("SMALL1", 10.0),
                _tier_market("SMALL2", 20.0),
                _tier_market("BIG1", 150.0),
                _tier_market("BIG2", 400.0),
            ],
        )
        await _add_closed(session_factory, "SMALL1", 120.0)

        await scheduler._refresh_tradable_epics()

        assert scheduler._risk_tier.index == 2  # 100-200 € band
        assert scheduler._tradable_epics[0] == "BIG1"

    async def test_open_position_is_kept_outside_its_tier(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming)
        self._wire(
            scheduler,
            [
                _tier_market("SMALL1", 10.0),
                _tier_market("SMALL2", 20.0),
                _tier_market("BIG1", 150.0),
            ],
        )
        await _add_open(session_factory, "BIG1")

        await scheduler._refresh_tradable_epics()

        # Flat day = tier 0, yet the 150 € market holding a position stays in.
        assert scheduler._tradable_epics[0] == "BIG1"
        assert len(scheduler._tradable_epics) == 2

    async def test_reselect_is_a_noop_while_the_tier_holds(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming)
        self._wire(scheduler, [_tier_market("SMALL1", 10.0)])
        await scheduler._refresh_tradable_epics()
        streaming.set_epics.reset_mock()

        await _add_closed(session_factory, "SMALL1", 5.0)  # still under 30 €
        await scheduler._maybe_reselect_risk_tier()

        streaming.set_epics.assert_not_awaited()

    async def test_reselect_switches_the_list_intraday(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming)
        self._wire(
            scheduler,
            [
                _tier_market("SMALL1", 10.0),
                _tier_market("SMALL2", 20.0),
                _tier_market("MID1", 50.0),
                _tier_market("MID2", 60.0),
            ],
        )
        await scheduler._refresh_tradable_epics()
        assert sorted(scheduler._tradable_epics) == ["SMALL1", "SMALL2"]

        await _add_closed(session_factory, "SMALL1", 45.0)
        await scheduler._maybe_reselect_risk_tier()

        # Re-picked from the cached snapshot — no second /markets fetch.
        assert scheduler._scanner.get_all_market_infos.await_count == 1
        assert sorted(scheduler._tradable_epics) == ["MID1", "MID2"]
        assert scheduler._risk_tier.index == 1

    async def test_a_giveback_walks_the_list_back_down(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming)
        self._wire(
            scheduler,
            [
                _tier_market("SMALL1", 10.0),
                _tier_market("SMALL2", 20.0),
                _tier_market("MID1", 50.0),
                _tier_market("MID2", 60.0),
            ],
        )
        await _add_closed(session_factory, "MID1", 45.0)
        await scheduler._refresh_tradable_epics()
        assert sorted(scheduler._tradable_epics) == ["MID1", "MID2"]

        await _add_closed(session_factory, "MID2", -40.0)  # day back to +5 €
        await scheduler._maybe_reselect_risk_tier()

        assert sorted(scheduler._tradable_epics) == ["SMALL1", "SMALL2"]
        assert scheduler._risk_tier.index == 0


class TestFollowTradedEpics:
    """A market traded today keeps its slot once the trade is over.

    The point is not to re-trade it (the same-day re-open gate still refuses):
    it is to keep recording the curve of a market the bot picked at time T, so
    the rest of the day shows what the exit left behind.
    """

    def _wire(self, scheduler, markets):
        scheduler._scanner.get_all_market_infos = AsyncMock(return_value=markets)
        scheduler._scanner.select_tradable = MagicMock(return_value=markets)
        scheduler._scanner.get_non_tradable_reasons = MagicMock(return_value={})
        scheduler._persist_epic_enrichment = AsyncMock()
        scheduler._persist_tradable_flags = AsyncMock()

    def _markets(self):
        return [
            _tier_market("SMALL1", 10.0, spread=0.001),
            _tier_market("SMALL2", 20.0, spread=0.002),
            _tier_market("BIG1", 400.0, spread=0.003),
        ]

    async def test_closed_epic_keeps_its_slot_out_of_tier(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming, follow=1)
        self._wire(scheduler, self._markets())
        await _add_closed(session_factory, "BIG1", 0.0)  # flat: still tier 0

        await scheduler._refresh_tradable_epics()

        # Tier 0 would drop the 400 € market; the follow-up slot keeps it, and
        # ahead of the band so the cap can never cut it.
        assert scheduler._tradable_epics == ["BIG1", "SMALL1"]
        # And it stays on the live feed.
        streamed = streaming.set_epics.await_args.args[0]
        assert "BIG1" in streamed
        # The day's live list (shown on the dashboard) keeps it too.
        assert "BIG1" in scheduler.live_epics

    async def test_follow_cap_keeps_the_latest_exits(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming, cap=3, follow=1)
        self._wire(scheduler, self._markets())
        await _add_closed(session_factory, "SMALL2", 0.0, time(9, 0))
        await _add_closed(session_factory, "BIG1", 0.0, time(11, 30))

        await scheduler._refresh_tradable_epics()

        # One follow-up slot for two exits: the most recent one takes it. SMALL2
        # is not lost — it simply competes on risk again, and tier 0 keeps it.
        assert scheduler._tradable_epics[0] == "BIG1"
        assert set(scheduler._tradable_epics) == {"BIG1", "SMALL1", "SMALL2"}

    async def test_zero_drops_the_market_once_the_trade_is_over(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming, follow=0)
        self._wire(scheduler, self._markets())
        await _add_closed(session_factory, "BIG1", 0.0)

        await scheduler._refresh_tradable_epics()

        assert scheduler._tradable_epics == ["SMALL1", "SMALL2"]

    async def test_an_open_position_outranks_a_follow_up(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming, cap=1, follow=1)
        self._wire(scheduler, self._markets())
        await _add_closed(session_factory, "BIG1", 0.0)
        await _add_open(session_factory, "SMALL2")

        await scheduler._refresh_tradable_epics()

        # The single slot goes to the live position, never to the finished trade.
        assert scheduler._tradable_epics == ["SMALL2"]

    async def test_a_fresh_exit_re_picks_the_list_intraday(self, session_factory):
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = _tier_scheduler(session_factory, streaming, follow=1)
        self._wire(scheduler, self._markets())
        await scheduler._refresh_tradable_epics()
        assert scheduler._tradable_epics == ["SMALL1", "SMALL2"]
        streaming.set_epics.reset_mock()

        # A close the scheduler never saw as a pin (tier unchanged, P&L flat):
        # the follow-up set alone must trigger the re-pick.
        await _add_closed(session_factory, "BIG1", 0.0)
        await scheduler._maybe_reselect_risk_tier()

        assert scheduler._tradable_epics == ["BIG1", "SMALL1"]
        streaming.set_epics.assert_awaited_once()


class TestStreamingKeepsOpenPositions:
    async def test_open_position_epic_stays_subscribed_when_capped(
        self, session_factory
    ):
        """Legacy (risk tiers off) path: the class-diversified cap keeps the pins."""
        settings = MagicMock()
        settings.strategy_hour_close = 17
        settings.streaming_max_epics = 2  # force the cap with 3 candidates
        settings.epic_risk_tiers_enabled = False
        settings.epic_follow_closed_max = 0
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = BotScheduler(
            settings=settings,
            client=MagicMock(),
            buffer=MagicMock(),
            market_data=MagicMock(),
            recorder=MagicMock(),
            epics=["A", "B", "C"],
            session_factory=session_factory,
            candle_store=MagicMock(),
            streaming=streaming,
        )

        # Epic A holds an open position but would be dropped by the cap below.
        async with session_factory() as session:
            session.add(
                Position(
                    epic="A",
                    epic_name="A",
                    date=date(2026, 6, 24),
                    state=PositionState.OPEN,
                )
            )
            await session.commit()

        ma, mb, mc = _market("A"), _market("B"), _market("C")
        scheduler._scanner.get_all_market_infos = AsyncMock(return_value=[ma, mb, mc])
        scheduler._scanner.select_tradable = MagicMock(return_value=[ma, mb, mc])
        scheduler._scanner.select_diversified_subset = MagicMock(return_value=[mb, mc])
        scheduler._scanner.get_non_tradable_reasons = MagicMock(return_value={})
        scheduler._persist_epic_enrichment = AsyncMock()
        scheduler._persist_tradable_flags = AsyncMock()
        # Nothing published yet: the live list falls back to the tradable seed.
        assert scheduler.live_epics == ["A", "B", "C"]

        await scheduler._refresh_tradable_epics()

        # The analysis set is the capped subset — A is dropped for *new* trades.
        assert scheduler._tradable_epics == ["B", "C"]
        # But A (open position) is still streamed, and listed first so it survives
        # set_epics' truncation to the IG subscription cap.
        streaming.set_epics.assert_awaited_once()
        streamed = streaming.set_epics.await_args.args[0]
        assert streamed[0] == "A"
        assert set(streamed) == {"A", "B", "C"}
        # The live list is what the stream actually subscribes: capped like it.
        assert scheduler.live_epics == ["A", "B"]

    async def test_open_epic_no_longer_tradeable_is_force_closed(
        self, session_factory, monkeypatch
    ):
        """Safety net: an open position whose market is no longer TRADEABLE is
        force-closed during the hourly refresh."""
        import src.core.scheduler as scheduler_mod

        settings = MagicMock()
        settings.strategy_hour_close = 17
        settings.streaming_max_epics = 40
        settings.epic_follow_closed_max = 0
        scheduler = BotScheduler(
            settings=settings,
            client=MagicMock(),
            buffer=MagicMock(),
            market_data=MagicMock(),
            recorder=MagicMock(),
            epics=["A", "B"],
            session_factory=session_factory,
            candle_store=MagicMock(),
            streaming=None,
        )

        async with session_factory() as session:
            session.add(
                Position(
                    epic="A",
                    epic_name="A",
                    date=date(2026, 6, 26),
                    state=PositionState.OPEN,
                )
            )
            await session.commit()

        # A is open but now CLOSED on IG; B is fine.
        ma, mb = _market("A", status="CLOSED"), _market("B")
        scheduler._scanner.get_all_market_infos = AsyncMock(return_value=[ma, mb])
        scheduler._scanner.select_tradable = MagicMock(return_value=[mb])
        scheduler._scanner.get_non_tradable_reasons = MagicMock(return_value={})
        scheduler._persist_epic_enrichment = AsyncMock()
        scheduler._persist_tradable_flags = AsyncMock()

        # Capture the close_epics call on the TradingService built inside.
        trading = MagicMock()
        trading.close_epics = AsyncMock(return_value=1)
        monkeypatch.setattr(
            scheduler_mod, "TradingService", MagicMock(return_value=trading)
        )

        await scheduler._refresh_tradable_epics()

        trading.close_epics.assert_awaited_once()
        epics_arg, reason_arg = trading.close_epics.await_args.args
        assert epics_arg == {"A"}
        assert reason_arg == "market_closed"


class TestTwoSidedRankerSelection:
    """A ranker declaring ``emits_shorts`` may open SELL on the automatic path.

    Every entry before ``open_fade`` / ``open_pullback`` was long-only, and both
    the selector (which dropped non-BUY intents) and the shared pre-open gate
    (``allow_short=False``) enforced that. A two-sided ranker must have its SELL
    intents kept *and* have ``allow_short`` forwarded down to the gate — the two
    halves are separate, so both are asserted here.
    """

    def _scheduler(self, session_factory, monkeypatch, *, emits_shorts: bool):
        streaming = MagicMock()
        scheduler = _streaming_scheduler(session_factory, streaming)
        strategy = OpenSafeRanking()
        # Toggle only the two-sided flag; everything else stays the sibling
        # ranker's behaviour so the test isolates the SELL plumbing.
        strategy.emits_shorts = emits_shorts
        strategy.allow_same_day_reopen = True
        scheduler._strategy = strategy
        scheduler._close_profile_obj = MagicMock()
        epics = [f"E{i}" for i in range(4)]
        scheduler._tradable_epics = epics

        warmup = strategy.warmup
        base = datetime.now(UTC) - timedelta(minutes=warmup)
        for e in epics:
            for i in range(warmup):
                scheduler._buffer.add_candle(e, _candle(base + timedelta(minutes=i)))

        # E0/E2 score SELL, E1/E3 score BUY, descending so order is deterministic.
        scores = {e: float(len(epics) - i) for i, e in enumerate(epics)}
        scheduler._strategy.evaluate = MagicMock(
            side_effect=lambda epic, buf: EntryIntent(
                epic=epic,
                direction="SELL" if int(epic[1:]) % 2 == 0 else "BUY",
                score=scores[epic],
            )
        )
        scheduler._tradable_markets = [
            SimpleNamespace(epic=e, funds_needed=100.0) for e in epics
        ]
        scheduler._account_available_funds = AsyncMock(return_value=1000.0)

        opened: list[tuple[str, str]] = []
        gate_calls: list[bool] = []

        async def _open(trading, intent, buf, *, allow_short=False, **kwargs):
            opened.append((intent.epic, intent.direction))
            return (
                Position(
                    epic=intent.epic,
                    epic_name=intent.epic,
                    date=date.today(),
                    state=PositionState.OPEN,
                    level_open=1.0,
                ),
                None,
            )

        scheduler.open_epic_guarded = AsyncMock(side_effect=_open)

        async def _can_open(intent, *, allow_short=False, buf=None, **gates):
            gate_calls.append(allow_short)
            return True, None

        trading_stub = MagicMock()
        trading_stub.can_open_intent = AsyncMock(side_effect=_can_open)
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )
        return scheduler, opened, gate_calls

    async def test_two_sided_ranker_opens_both_directions(
        self, session_factory, monkeypatch
    ):
        scheduler, opened, gate_calls = self._scheduler(
            session_factory, monkeypatch, emits_shorts=True
        )

        await scheduler._select_and_open()

        # Both sides survive the selector, ranked by score.
        assert opened == [("E0", "SELL"), ("E1", "BUY"), ("E2", "SELL"), ("E3", "BUY")]
        # ...and the long-only pre-open gate was lifted for every one of them.
        assert gate_calls == [True, True, True, True]

    async def test_an_open_that_raises_moves_on_to_the_next_pick(
        self, session_factory, monkeypatch
    ):
        # No network on the first pick's pre-order read: the pass used to abort
        # there, and the one-series-per-day brake then froze a one-leg basket.
        scheduler, opened, _ = self._scheduler(
            session_factory, monkeypatch, emits_shorts=True
        )
        real_open = scheduler.open_epic_guarded.side_effect

        async def _open(trading, intent, buf, **kwargs):
            if intent.epic == "E0":
                raise httpx.ConnectError("no route")
            return await real_open(trading, intent, buf, **kwargs)

        scheduler.open_epic_guarded = AsyncMock(side_effect=_open)

        await scheduler._select_and_open()

        assert [epic for epic, _ in opened] == ["E1", "E2", "E3"]
        # Nothing was sent for E0, so it stays free for a later pass.
        assert "E0" not in scheduler._broker_refused

    async def test_long_only_ranker_still_drops_sells(
        self, session_factory, monkeypatch
    ):
        scheduler, opened, gate_calls = self._scheduler(
            session_factory, monkeypatch, emits_shorts=False
        )

        await scheduler._select_and_open()

        # The default stays long-only: SELL candidates never reach the open path.
        assert opened == [("E1", "BUY"), ("E3", "BUY")]
        assert gate_calls == [False, False]


class TestMinParticipationCount:
    """``min_participation_count`` — an absolute candidate floor, not a ratio.

    ``open_steady`` requires strictly more than 20 candidate epics for a ranking to
    be valid. No ``min_participation_ratio`` expresses that on a universe whose
    size drifts between 40 and 51 epics across a session, so the count gate carries
    the rule and the ratio gate is disabled.
    """

    @staticmethod
    def _warm_up(scheduler: BotScheduler, epic: str, count: int) -> None:
        base = datetime.now(UTC) - timedelta(minutes=count)
        for i in range(count):
            scheduler._buffer.add_candle(epic, _candle(base + timedelta(minutes=i)))

    def _scheduler(self, session_factory, ready: int):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._strategy = OpenSteady()
        scheduler._tradable_epics = [f"E{i}" for i in range(40)]
        scheduler._strategy.evaluate = MagicMock(return_value=None)
        for i in range(ready):
            self._warm_up(scheduler, f"E{i}", scheduler._strategy.warmup)
        return scheduler

    async def test_twenty_candidates_is_not_enough(self, session_factory):
        # Exactly 20 ready: the spec wants strictly MORE than 20.
        scheduler = self._scheduler(session_factory, ready=20)

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_twenty_one_candidates_runs_the_tournament(self, session_factory):
        scheduler = self._scheduler(session_factory, ready=21)

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 21

    async def test_the_ratio_gate_alone_would_have_allowed_it(self, session_factory):
        """The count gate is what blocks — the disabled ratio gate would not.

        20 of 40 warmed up is 50%, which ``min_participation_ratio = 0.5`` would
        also refuse; the point here is that ``open_steady`` sets the ratio to 0.0,
        so without the count gate the thin pool would have been crowned.
        """
        scheduler = self._scheduler(session_factory, ready=20)
        assert scheduler._strategy.min_participation_ratio == 0.0
        # Ratio disabled => ready (20) > 0.0 * 40, so only the count gate can stop it.
        scheduler._strategy.min_participation_count = 0

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 20


class TestBlockOpenWhileAlive:
    """``block_open_while_alive`` — stop opening beside a secured winner only.

    A position is *alive* once its software stop (``level_follower``) has ratcheted
    past ``level_margin`` while the close-out price is in profit. A position merely
    *waiting* for its move must NOT block: it may not sit on an opportunity.
    """

    @staticmethod
    def _warm_up(scheduler: BotScheduler, epic: str, count: int) -> None:
        base = datetime.now(UTC) - timedelta(minutes=count)
        for i in range(count):
            scheduler._buffer.add_candle(epic, _candle(base + timedelta(minutes=i)))

    def _scheduler(self, session_factory):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._strategy = OpenSteady()
        # The alive brake must be reached before the participation gate matters.
        scheduler._strategy.min_participation_count = 0
        scheduler._tradable_epics = [f"E{i}" for i in range(3)]
        scheduler._strategy.evaluate = MagicMock(return_value=None)
        for i in range(3):
            self._warm_up(scheduler, f"E{i}", scheduler._strategy.warmup)
        return scheduler

    @staticmethod
    async def _add(session_factory, **levels) -> None:
        async with session_factory() as session:
            session.add(
                Position(
                    epic="HELD",
                    epic_name="HELD",
                    date=date.today(),
                    state=PositionState.OPEN,
                    **levels,
                )
            )
            await session.commit()

    async def test_secured_winner_blocks_opening(self, session_factory):
        scheduler = self._scheduler(session_factory)
        # Software stop past the margin: the gain is locked in.
        await self._add(
            session_factory,
            direction="BUY",
            level_zero=100,
            level_margin=102,
            level_follower=103,
        )
        # A live price in profit, so both alive conditions hold.
        scheduler._buffer.add_candle("HELD", _candle(datetime.now(UTC)))
        scheduler._buffer.get("HELD").candles[-1].bid_close = 110.0

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_waiting_position_does_not_block(self, session_factory):
        scheduler = self._scheduler(session_factory)
        # Stop still short of the margin — the trade is waiting, not alive.
        await self._add(
            session_factory,
            direction="BUY",
            level_zero=100,
            level_margin=102,
            level_follower=98,
        )

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3

    async def test_short_is_judged_mirrored(self, session_factory):
        scheduler = self._scheduler(session_factory)
        # SELL: profit is down, so a locked stop sits BELOW the margin.
        await self._add(
            session_factory,
            direction="SELL",
            level_zero=100,
            level_margin=98,
            level_follower=97,
        )
        scheduler._buffer.add_candle("HELD", _candle(datetime.now(UTC)))
        scheduler._buffer.get("HELD").candles[-1].offer_close = 90.0

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_short_with_a_stop_the_wrong_side_does_not_block(
        self, session_factory
    ):
        scheduler = self._scheduler(session_factory)
        # Same numbers as a locked long, which for a SELL means NOT yet locked.
        await self._add(
            session_factory,
            direction="SELL",
            level_zero=100,
            level_margin=98,
            level_follower=103,
        )

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3

    async def test_row_without_levels_does_not_block(self, session_factory):
        """An adopted/legacy row cannot be judged — it must not freeze opening."""
        scheduler = self._scheduler(session_factory)
        await self._add(session_factory, direction="BUY")

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3

    async def test_locked_stop_with_no_live_price_still_blocks(self, session_factory):
        """Condition 1 is decisive: a missing feed must not unsecure a winner."""
        scheduler = self._scheduler(session_factory)
        await self._add(
            session_factory,
            direction="BUY",
            level_zero=100,
            level_margin=102,
            level_follower=103,
        )
        # No candle for HELD at all — the live-price confirmation is skipped.
        assert scheduler._buffer.get("HELD") is None

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_other_strategies_are_unaffected(self, session_factory):
        """The brake is opt-in: a ranker that does not declare it keeps opening."""
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._strategy = OpenSafeRanking()
        assert scheduler._strategy.block_open_while_alive is False
        # Neutralise the sibling's own participation ratio so the only thing that
        # could stop this pass is the alive brake it does not declare.
        scheduler._strategy.min_participation_ratio = 0.0
        scheduler._strategy.evaluate = MagicMock(return_value=None)
        scheduler._tradable_epics = [f"E{i}" for i in range(3)]
        for i in range(3):
            self._warm_up(scheduler, f"E{i}", scheduler._strategy.warmup)
        await self._add(
            session_factory,
            direction="BUY",
            level_zero=100,
            level_margin=102,
            level_follower=103,
        )

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3


class TestRecoveryRevert:
    """``ALLOW_RECOVERY_REVERT``: flip the side after an opening-stop loss.

    A position taken out at a loss by the stop it was OPENED with means the
    market walked through the level the trade was built on, so the bot opens the
    opposite side at once (see ``BotScheduler._revert_after_stop_loss``). The
    reverse open goes through the shared guarded path with the long-only and
    same-day-re-open gates lifted, and is capped at one hop.

    Two rules must agree: the bookkeeping one (which stop fired — covered by
    ``tests/test_execution_gates.py``) and the curve one (did the market actually
    break through it). The wiring of the second is what is checked here: the
    scheduler must build the curve **since the open** from the live buffer and drop
    the revert when it is a drift, a chop or a grazed stop.
    """

    #: Fixed open instant, so the candle timestamps and ``time_open`` line up
    #: without depending on the wall clock.
    OPENED_AT = datetime(2026, 8, 3, 9, 59, 30, tzinfo=UTC)

    #: A clean break: five 1-minute candles walking straight from the opening
    #: level (1.10000) through the stop placed at open (1.09850).
    CLEAN_BREAK = [1.09960, 1.09920, 1.09880, 1.09840, 1.09800]

    def _scheduler(
        self,
        session_factory,
        *,
        allow: bool = True,
        curve: list[float] | None = None,
        first_candle_minute: int = 0,
    ) -> BotScheduler:
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._settings.allow_recovery_revert = allow  # real bool, not a Mock
        # Skip building a real close profile from the MagicMock settings.
        scheduler._close_profile_obj = MagicMock()
        scheduler._close_profile_obj.is_group_aware = False
        # The curve the revert filter reads: one candle per minute from the open.
        # ``first_candle_minute`` shifts the whole series (negative = candles that
        # predate the open, which the filter must not count).
        for offset, bid in enumerate(self.CLEAN_BREAK if curve is None else curve):
            scheduler._buffer.add_candle(
                "E",
                _candle(
                    self.OPENED_AT + timedelta(minutes=first_candle_minute + offset),
                    bid,
                ),
            )
        return scheduler

    def _stub_open(self, scheduler) -> list[dict]:
        """Record every guarded open instead of touching IG."""
        calls: list[dict] = []

        async def _open(trading, intent, buf, **kwargs):
            calls.append({"direction": intent.direction, "epic": intent.epic, **kwargs})
            return (
                Position(
                    epic=intent.epic,
                    epic_name=intent.epic,
                    date=date.today(),
                    direction=intent.direction,
                    state=PositionState.OPEN,
                    level_open=1.0,
                ),
                None,
            )

        scheduler.open_epic_guarded = AsyncMock(side_effect=_open)
        return calls

    @classmethod
    def _stopped_out(cls, *, held_minutes: float = 5.5, **overrides) -> Position:
        """A long closed at a loss on the stop placed at open, after a clean break.

        ``held_minutes`` sets ``time_close``, i.e. how long the walk to the stop
        took — the drift test of the curve filter reads it.
        """
        fields = {
            "epic": "E",
            "epic_name": "E",
            "date": cls.OPENED_AT.date(),
            "time_open": cls.OPENED_AT.time(),
            "time_close": (cls.OPENED_AT + timedelta(minutes=held_minutes)).time(),
            "direction": "BUY",
            "state": PositionState.CLOSE,
            "reason_open": "auto",
            "reason_close": "closed_externally",
            "level_open": Decimal("1.10000"),
            "level_close": Decimal("1.09800"),
            "level_follower": Decimal("1.09850"),
            "stop_update": 0,
            "stop_history": [{"t": "1", "level": 1.09850, "broker": 1.09800}],
            "euro": Decimal("-12.500"),
        }
        fields.update(overrides)
        return Position(**fields)

    async def test_opening_stop_loss_opens_the_reverse_side(self, session_factory):
        scheduler = self._scheduler(session_factory)
        calls = self._stub_open(scheduler)
        position = self._stopped_out()

        async with session_factory() as session:
            session.add(position)
            await session.commit()
            reverse = await scheduler._revert_after_stop_loss(
                session, position, scheduler._build_trade_config()
            )

        assert reverse is not None
        # The reverse of a long is a short, so the long-only gate must be lifted,
        # and the epic was traded seconds ago so the same-day gate must be too.
        assert calls == [
            {
                "direction": "SELL",
                "epic": "E",
                "allow_short": True,
                "allow_reopen": True,
            }
        ]
        # Not a manual open: the auto-open switch still governs the revert.
        assert "manual" not in calls[0]
        assert reverse.reason_open == "recovery_revert"

    async def test_short_stopped_out_reverts_to_a_long(self, session_factory):
        # Mirror curve: a clean break UP through the short's stop (1.10150).
        scheduler = self._scheduler(
            session_factory,
            curve=[1.10040, 1.10080, 1.10120, 1.10160, 1.10200],
        )
        calls = self._stub_open(scheduler)
        position = self._stopped_out(
            direction="SELL",
            level_close=Decimal("1.10200"),
            level_follower=Decimal("1.10150"),
            stop_history=[{"t": "1", "level": 1.10150, "broker": 1.10200}],
        )

        async with session_factory() as session:
            await scheduler._revert_after_stop_loss(
                session, position, scheduler._build_trade_config()
            )

        assert [c["direction"] for c in calls] == ["BUY"]

    async def test_policy_off_never_reverts(self, session_factory):
        scheduler = self._scheduler(session_factory, allow=False)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session, self._stopped_out(), scheduler._build_trade_config()
            )

        assert reverse is None and calls == []

    async def test_a_win_never_reverts(self, session_factory):
        scheduler = self._scheduler(session_factory)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(euro=Decimal("9.000"), reason_close="win"),
                scheduler._build_trade_config(),
            )

        assert reverse is None and calls == []

    async def test_a_revert_is_not_reverted_again(self, session_factory):
        # Single hop: a stopped-out revert does not flip back, so a choppy market
        # cannot ping-pong the account through an endless BUY/SELL sequence.
        scheduler = self._scheduler(session_factory)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(reason_open="recovery_revert"),
                scheduler._build_trade_config(),
            )

        assert reverse is None and calls == []

    async def test_no_price_data_skips_the_revert(self, session_factory):
        scheduler = self._scheduler(session_factory)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(epic="NOFEED", epic_name="NOFEED"),
                scheduler._build_trade_config(),
            )

        assert reverse is None and calls == []

    async def test_slow_leak_to_the_stop_does_not_revert(self, session_factory):
        # The epic leaked down to the stop in forty tiny steps: no candle carries
        # the move, so there is nothing to ride on the other side.
        drift = [1.10000 - 0.00005 * i for i in range(1, 41)]
        scheduler = self._scheduler(session_factory, curve=drift)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(held_minutes=41),
                scheduler._build_trade_config(),
            )

        assert reverse is None and calls == []

    async def test_flat_range_broken_by_one_candle_reverts(self, session_factory):
        # Fifteen quiet minutes then one candle through the stop: the holding time
        # says "flat", the candle says "break" — and the break is what counts.
        flat = [1.09990 + 0.00005 * (i % 3) for i in range(15)] + [1.09800]
        scheduler = self._scheduler(session_factory, curve=flat)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(held_minutes=16),
                scheduler._build_trade_config(),
            )

        assert reverse is not None and [c["direction"] for c in calls] == ["SELL"]

    async def test_oscillating_curve_does_not_revert(self, session_factory):
        # Chop that eventually bumps into the stop: no direction to take.
        chop = [
            1.09990,
            1.09930,
            1.09990,
            1.09920,
            1.09980,
            1.09910,
            1.09970,
            1.09900,
            1.09960,
            1.09890,
            1.09950,
            1.09800,
        ]
        scheduler = self._scheduler(session_factory, curve=chop)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(held_minutes=12),
                scheduler._build_trade_config(),
            )

        assert reverse is None and calls == []

    async def test_grazed_stop_does_not_revert(self, session_factory):
        # A wick took the stop out (1.09850) and price is already back above it.
        grazed = [1.09960, 1.09920, 1.09880, 1.09840, 1.09900]
        scheduler = self._scheduler(session_factory, curve=grazed)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session, self._stopped_out(), scheduler._build_trade_config()
            )

        assert reverse is None and calls == []

    async def test_curve_before_the_open_is_not_counted(self, session_factory):
        # The buffer holds only candles that predate the open (feed gap since):
        # the curve is unknown, which is not a licence to revert.
        scheduler = self._scheduler(
            session_factory, curve=[1.09800], first_candle_minute=-10
        )
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(held_minutes=10),
                scheduler._build_trade_config(),
            )

        assert reverse is None and calls == []

    async def test_stop_out_before_the_first_candle_reverts(self, session_factory):
        # Stopped out inside a minute: there is no curve to read yet, and a stop-out
        # that fast is a break — the missing candles must not block the revert.
        scheduler = self._scheduler(session_factory, curve=[1.09800])
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session,
                self._stopped_out(held_minutes=1),
                scheduler._build_trade_config(),
            )

        assert reverse is not None and [c["direction"] for c in calls] == ["SELL"]

    async def test_gate_refusal_is_not_an_error(self, session_factory):
        scheduler = self._scheduler(session_factory)
        scheduler.open_epic_guarded = AsyncMock(
            return_value=(None, "Market E closes soon")
        )

        async with session_factory() as session:
            reverse = await scheduler._revert_after_stop_loss(
                session, self._stopped_out(), scheduler._build_trade_config()
            )

        assert reverse is None

    async def test_monitor_reverts_after_a_software_stop_close(
        self, session_factory, monkeypatch
    ):
        """The monitor tick that closes on the follower opens the reverse side."""
        scheduler = self._scheduler(session_factory)
        calls = self._stub_open(scheduler)

        async with session_factory() as session:
            position = self._stopped_out(state=PositionState.OPEN)
            session.add(position)
            await session.commit()

        async def _manage(position, current_bid, buf=None, **kwargs):
            # Stand in for the real close: the software backstop fired on the
            # stop placed at open.
            position.state = PositionState.CLOSE
            position.reason_close = "stop"
            return True

        trading_stub = MagicMock()
        trading_stub.manage_position = AsyncMock(side_effect=_manage)
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )

        await scheduler._monitor_positions()

        assert [c["direction"] for c in calls] == ["SELL"]

    async def test_sync_reverts_a_broker_stop_out(self, session_factory, monkeypatch):
        """A stop filled at IG is only seen by the sync — it reverts too."""
        scheduler = self._scheduler(session_factory)
        calls = self._stub_open(scheduler)
        closed = self._stopped_out()

        trading_stub = MagicMock()
        trading_stub.sync_open_positions = AsyncMock(return_value={})
        trading_stub.sync_fetch_failed = False
        trading_stub.reconciled_closed = [closed]
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )

        await scheduler._sync_positions()

        assert [c["direction"] for c in calls] == ["SELL"]


class TestRequireFlatBook:
    """``require_flat_book`` — open in *series*, never top up.

    ``open_five`` opens a basket of five in one pass and then waits for the book to
    be **completely** empty before opening the next one, so a series can be judged
    as a whole. It is deliberately stricter than ``block_open_while_alive``: any
    open position blocks, secured or not, and a row too incomplete to judge blocks
    too (that brake lets both through).
    """

    @staticmethod
    def _warm_up(scheduler: BotScheduler, epic: str, count: int) -> None:
        base = datetime.now(UTC) - timedelta(minutes=count)
        for i in range(count):
            scheduler._buffer.add_candle(epic, _candle(base + timedelta(minutes=i)))

    def _scheduler(self, session_factory, strategy):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._strategy = strategy
        # The participation gates are exercised on their own elsewhere; keep the
        # universe small so this test isolates the flat-book brake.
        strategy.min_participation_ratio = 0.0
        strategy.min_participation_count = 0
        scheduler._tradable_epics = [f"E{i}" for i in range(3)]
        strategy.evaluate = MagicMock(return_value=None)
        for i in range(3):
            self._warm_up(scheduler, f"E{i}", strategy.warmup)
        return scheduler

    @staticmethod
    async def _add_position(session_factory, **fields) -> None:
        async with session_factory() as session:
            session.add(
                Position(
                    epic="HELD",
                    epic_name="HELD",
                    date=date.today(),
                    state=PositionState.OPEN,
                    **fields,
                )
            )
            await session.commit()

    async def test_an_empty_book_runs_the_tournament(self, session_factory):
        scheduler = self._scheduler(session_factory, OpenFive())

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3

    async def test_any_open_position_blocks_the_next_series(self, session_factory):
        scheduler = self._scheduler(session_factory, OpenFive())
        # One open position out of a basket of five: the four free slots are NOT
        # topped up — the whole series waits.
        await self._add_position(session_factory, direction="BUY")

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_a_waiting_position_blocks_too(self, session_factory):
        """Where it differs from ``block_open_while_alive``.

        This position's software stop is nowhere near its margin, so it is merely
        *waiting* and the alive brake would let the selector keep opening. The
        series model blocks anyway.
        """
        scheduler = self._scheduler(session_factory, OpenFive())
        await self._add_position(
            session_factory,
            direction="BUY",
            level_zero=100,
            level_margin=102,
            level_follower=98,
        )

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_other_strategies_are_unaffected(self, session_factory):
        """The brake is opt-in: a ranker that does not declare it keeps opening."""
        strategy = OpenSafeRanking()
        scheduler = self._scheduler(session_factory, strategy)
        assert strategy.require_flat_book is False
        await self._add_position(session_factory, direction="BUY")

        await scheduler._select_and_open()

        assert strategy.evaluate.call_count == 3


class TestOneSeriesPerDay:
    """``one_series_per_day`` — ``open_basket`` opens one basket a day, no more.

    ``require_flat_book`` alone would open a second basket the moment the first
    one closed; the once-a-day brake keeps the selector shut for the rest of the
    day once anything has been opened today, open or closed.
    """

    def _scheduler(self, session_factory, strategy):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._strategy = strategy
        strategy.min_participation_ratio = 0.0
        strategy.min_participation_count = 0
        scheduler._tradable_epics = [f"E{i}" for i in range(3)]
        strategy.evaluate = MagicMock(return_value=None)
        base = datetime.now(UTC) - timedelta(minutes=strategy.warmup)
        for i in range(3):
            for k in range(strategy.warmup):
                scheduler._buffer.add_candle(
                    f"E{i}", _candle(base + timedelta(minutes=k))
                )
        return scheduler

    @staticmethod
    async def _add_closed_today(session_factory) -> None:
        async with session_factory() as session:
            session.add(
                Position(
                    epic="DONE",
                    epic_name="DONE",
                    date=date.today(),
                    state=PositionState.CLOSE,
                )
            )
            await session.commit()

    async def test_a_fresh_day_runs_the_tournament(self, session_factory):
        scheduler = self._scheduler(session_factory, OpenBasket())

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3

    async def test_a_closed_basket_is_not_replaced_today(self, session_factory):
        scheduler = self._scheduler(session_factory, OpenBasket())
        await self._add_closed_today(session_factory)

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_other_strategies_are_unaffected(self, session_factory):
        strategy = OpenFive()
        assert strategy.one_series_per_day is False
        scheduler = self._scheduler(session_factory, strategy)
        await self._add_closed_today(session_factory)

        await scheduler._select_and_open()

        assert strategy.evaluate.call_count == 3


class TestBasketGroupClose:
    """The monitor forwards a whole-book close and raises the 11:00 review."""

    def _scheduler(self, session_factory, monkeypatch, report: GroupPlanReport):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        for epic in ("A", "B"):
            scheduler._buffer.add_candle(epic, _candle(datetime.now(UTC)))
        profile = MagicMock()
        profile.is_group_aware = True
        profile.wants_trend = MagicMock(return_value=False)
        profile.group_member = MagicMock(side_effect=lambda p, bid, buf, **_kw: p.id)
        profile.explain_group = MagicMock(return_value=report)
        scheduler._close_profile_obj = profile

        seen: list[tuple[str, str | None]] = []

        async def _manage(
            position, current_bid, buf=None, *, group_close=None, **kwargs
        ):
            seen.append((position.epic, group_close))
            return False

        trading_stub = MagicMock()
        trading_stub.manage_position = AsyncMock(side_effect=_manage)
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )
        return scheduler, profile, seen

    @staticmethod
    def _report(**fields) -> GroupPlanReport:
        values = {
            "plan": {},
            "total_euro": -12.0,
            "gate_euro": 5.0,
            "armed": False,
            "valuations": [
                MemberValuation(1, 1.0, 0.0, False, 1.0, -2.0),
                MemberValuation(2, 1.0, 0.0, False, 1.0, -10.0),
            ],
            "unpriceable": [],
            "close_only": True,
        }
        values.update(fields)
        return GroupPlanReport(**values)

    async def test_the_close_reaches_every_position(self, session_factory, monkeypatch):
        report = self._report(armed=True, close_reason="basket_win", total_euro=9.0)
        scheduler, profile, seen = self._scheduler(session_factory, monkeypatch, report)
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        assert "now" in profile.explain_group.call_args.kwargs
        assert "day_book" in profile.explain_group.call_args.kwargs
        assert sorted(seen) == [("A", "basket_win"), ("B", "basket_win")]
        assert scheduler.signals.as_dicts() == []

    async def test_the_review_is_raised_once_on_the_worst_leg(
        self, session_factory, monkeypatch
    ):
        scheduler, _profile, seen = self._scheduler(
            session_factory, monkeypatch, self._report(review_due=True)
        )
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()
        await scheduler._monitor_positions()

        signals = scheduler.signals.as_dicts()
        assert len(signals) == 1
        assert signals[0]["kind"] == "review"
        assert signals[0]["epic"] == "B"  # the −10 € leg
        assert "-12.00" in signals[0]["note"]
        # Nothing closes: the review only asks the user.
        assert sorted(seen) == [("A", None), ("A", None), ("B", None), ("B", None)]
        # A review is not a pending bet for the same-bet gate.
        assert scheduler._pending_bets() == []

    async def test_the_close_alert_is_raised_once_and_closes_nothing(
        self, session_factory, monkeypatch
    ):
        scheduler, _profile, seen = self._scheduler(
            session_factory, monkeypatch, self._report(close_alert_due=True)
        )
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()
        await scheduler._monitor_positions()

        signals = scheduler.signals.as_dicts()
        assert len(signals) == 1
        assert signals[0]["kind"] == "review"
        assert signals[0]["epic"] == "B"
        assert signals[0]["note"].startswith("17:30")
        assert sorted(seen) == [("A", None), ("A", None), ("B", None), ("B", None)]


class TestRequireRangeBook:
    """``require_range_book`` — add a bet only into a book that has stopped moving.

    ``open_momentum`` opens one position at a time: while any open position's epic
    is still in a move (its regime reads anything but ``RANGE``) nothing new is
    opened, and only a book entirely in a range re-opens the door. An epic whose
    curve cannot be judged blocks too — the brake opens into a *demonstrably* quiet
    book, never into an unknown one, which is the opposite choice from
    ``block_open_while_alive``.
    """

    @staticmethod
    def _feed(scheduler: BotScheduler, epic: str, closes: list[float]) -> None:
        base = datetime.now(UTC) - timedelta(minutes=len(closes))
        for i, close in enumerate(closes):
            scheduler._buffer.add_candle(
                epic, _candle(base + timedelta(minutes=i), bid=close)
            )

    def _scheduler(self, session_factory, strategy=None):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        strategy = strategy or OpenMomentum()
        scheduler._strategy = strategy
        strategy.min_participation_ratio = 0.0
        strategy.min_participation_count = 0
        strategy.evaluate = MagicMock(return_value=None)
        scheduler._tradable_epics = [f"E{i}" for i in range(3)]
        for i in range(3):
            self._feed(scheduler, f"E{i}", [1.0] * strategy.warmup)
        return scheduler

    @staticmethod
    async def _add_open(session_factory, epic: str) -> None:
        async with session_factory() as session:
            session.add(
                Position(
                    epic=epic,
                    epic_name=epic,
                    date=date.today(),
                    state=PositionState.OPEN,
                )
            )
            await session.commit()

    async def test_an_empty_book_runs_the_tournament(self, session_factory):
        scheduler = self._scheduler(session_factory)

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3

    async def test_a_trending_open_position_blocks(self, session_factory):
        scheduler = self._scheduler(session_factory)
        await self._add_open(session_factory, "HELD")
        # A straight ramp: the position is still riding the move it was opened for.
        self._feed(scheduler, "HELD", [100.0 + i for i in range(60)])

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_a_book_entirely_in_range_opens(self, session_factory):
        scheduler = self._scheduler(session_factory)
        await self._add_open(session_factory, "HELD")
        # A flat, contained curve: RANGE, so the money committed is no longer
        # working and a new momentum trade may go on beside it.
        self._feed(scheduler, "HELD", [100.0] * 60)

        await scheduler._select_and_open()

        assert scheduler._strategy.evaluate.call_count == 3

    async def test_one_trending_epic_among_ranges_blocks(self, session_factory):
        """ "At least one in a trend" is the rule — not "the majority"."""
        scheduler = self._scheduler(session_factory)
        for epic in ("FLAT1", "FLAT2", "MOVING"):
            await self._add_open(session_factory, epic)
        self._feed(scheduler, "FLAT1", [100.0] * 60)
        self._feed(scheduler, "FLAT2", [200.0] * 60)
        self._feed(scheduler, "MOVING", [100.0 + i for i in range(60)])

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_an_unreadable_epic_blocks(self, session_factory):
        """No buffer at all: the book cannot be shown to be quiet, so it blocks."""
        scheduler = self._scheduler(session_factory)
        await self._add_open(session_factory, "HELD")
        assert scheduler._buffer.get("HELD") is None

        await scheduler._select_and_open()

        scheduler._strategy.evaluate.assert_not_called()

    async def test_other_strategies_are_unaffected(self, session_factory):
        """The brake is opt-in: a ranker that does not declare it keeps opening."""
        strategy = OpenSafeRanking()
        scheduler = self._scheduler(session_factory, strategy)
        assert strategy.require_range_book is False
        await self._add_open(session_factory, "HELD")
        self._feed(scheduler, "HELD", [100.0 + i for i in range(60)])

        await scheduler._select_and_open()

        assert strategy.evaluate.call_count == 3


class TestCrossEpicFilter:
    """``filter_ranked`` — the strategy's look at the sorted ranking before opening.

    The scheduler must apply the hook *after* the sort and *before* the first
    order, and must honour the shortened list: a refused candidate loses its slot
    to the next survivor rather than leaving a hole in the basket. The duplicate
    maths itself lives in ``tests/test_open_five.py``; here the hook is stubbed so
    only the wiring is under test.
    """

    def _scheduler(self, session_factory, monkeypatch, *, epic_count: int = 8):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        strategy = OpenFive()
        strategy.min_participation_ratio = 0.0
        strategy.min_participation_count = 0
        scheduler._strategy = strategy
        scheduler._close_profile_obj = MagicMock()
        epics = [f"E{i}" for i in range(epic_count)]
        scheduler._tradable_epics = epics

        base = datetime.now(UTC) - timedelta(minutes=strategy.warmup)
        for epic in epics:
            for i in range(strategy.warmup):
                scheduler._buffer.add_candle(epic, _candle(base + timedelta(minutes=i)))

        # Descending scores so the ranking order is deterministic and equals the
        # epic order.
        strategy.evaluate = MagicMock(
            side_effect=lambda epic, buf: EntryIntent(
                epic=epic, direction="BUY", score=float(epic_count - int(epic[1:]))
            )
        )
        scheduler._tradable_markets = [
            SimpleNamespace(epic=e, funds_needed=100.0) for e in epics
        ]
        scheduler._account_available_funds = AsyncMock(return_value=100_000.0)

        opened: list[str] = []

        async def _open(trading, intent, buf, *, allow_short=False, **kwargs):
            opened.append(intent.epic)
            return (
                Position(
                    epic=intent.epic,
                    epic_name=intent.epic,
                    date=date.today(),
                    state=PositionState.OPEN,
                    level_open=1.0,
                ),
                None,
            )

        scheduler.open_epic_guarded = AsyncMock(side_effect=_open)
        trading_stub = MagicMock()
        trading_stub.can_open_intent = AsyncMock(return_value=(True, None))
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )
        return scheduler, opened

    async def test_the_basket_is_opened_in_one_pass(self, session_factory, monkeypatch):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)

        await scheduler._select_and_open()

        # Five at once, best-ranked first — the series model.
        assert opened == ["E0", "E1", "E2", "E3", "E4"]

    async def test_refused_candidates_lose_their_slot_to_the_next(
        self, session_factory, monkeypatch
    ):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        # Stand in for the duplicate-shape veto: drop ranks 2 and 3.
        scheduler._strategy.filter_ranked = MagicMock(
            side_effect=lambda ranked: [ranked[0]] + ranked[3:]
        )

        await scheduler._select_and_open()

        # The basket is still five deep — E3/E4 were promoted into the free slots.
        assert opened == ["E0", "E3", "E4", "E5", "E6"]

    async def test_the_hook_sees_the_sorted_ranking(self, session_factory, monkeypatch):
        scheduler, _ = self._scheduler(session_factory, monkeypatch)
        seen: list[list[tuple[str, float]]] = []

        def _spy(ranked):
            seen.append([(i.epic, i.score) for i, _ in ranked])
            return ranked

        scheduler._strategy.filter_ranked = MagicMock(side_effect=_spy)

        await scheduler._select_and_open()

        assert len(seen) == 1
        scores = [score for _epic, score in seen[0]]
        assert scores == sorted(scores, reverse=True)

    async def test_filtering_everything_out_opens_nothing(
        self, session_factory, monkeypatch
    ):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        scheduler._strategy.filter_ranked = MagicMock(return_value=[])

        await scheduler._select_and_open()

        assert opened == []
        scheduler.open_epic_guarded.assert_not_called()


class TestGroupStopPrePass:
    """The monitor's whole-book pre-pass for a group-aware close profile.

    ``smartgroup`` claims "all these stops together still book a gain", which is
    only true if every open position is in the sum. The scheduler must therefore
    hand the profile a *complete* book or none at all, and feed each position its
    own resolved level.
    """

    def _scheduler(self, session_factory, monkeypatch, *, epics=("A", "B")):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        for epic in epics:
            scheduler._buffer.add_candle(epic, _candle(datetime.now(UTC)))

        profile = MagicMock()
        profile.is_group_aware = True
        profile.wants_trend = MagicMock(return_value=False)
        profile.group_member = MagicMock(side_effect=lambda p, bid, buf, **_kw: p.id)
        profile.explain_group = MagicMock(
            return_value=GroupPlanReport(
                plan={1: 1.5, 2: 2.5},
                total_euro=12.0,
                gate_euro=0.0,
                armed=True,
                valuations=[],
                unpriceable=[],
            )
        )
        scheduler._close_profile_obj = profile

        seen: list[tuple[str, float | None]] = []

        async def _manage(
            position, current_bid, buf=None, *, group_tighten=None, **kwargs
        ):
            seen.append((position.epic, group_tighten))
            return False

        trading_stub = MagicMock()
        trading_stub.manage_position = AsyncMock(side_effect=_manage)
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )
        return scheduler, profile, seen

    @staticmethod
    async def _add_positions(session_factory, epics) -> None:
        async with session_factory() as session:
            for i, epic in enumerate(epics, start=1):
                session.add(
                    Position(
                        id=i,
                        epic=epic,
                        epic_name=epic,
                        date=date.today(),
                        direction="BUY",
                        state=PositionState.OPEN,
                        level_open=Decimal("1.10000"),
                    )
                )
            await session.commit()

    async def test_each_position_gets_its_own_level(self, session_factory, monkeypatch):
        scheduler, profile, seen = self._scheduler(session_factory, monkeypatch)
        await self._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        assert profile.explain_group.call_args.args[0] == [1, 2]
        assert sorted(seen) == [("A", 1.5), ("B", 2.5)]

    async def test_an_unpriceable_position_skips_the_whole_plan(
        self, session_factory, monkeypatch
    ):
        # B cannot be priced, so its (possibly negative) contribution is missing
        # from the book total — planning on the remaining member would arm a
        # tightening the group cannot afford. B is still managed normally.
        scheduler, profile, seen = self._scheduler(session_factory, monkeypatch)
        profile.group_member = MagicMock(
            side_effect=lambda p, bid, buf, **_kw: p.id if p.epic == "A" else None
        )
        await self._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        profile.explain_group.assert_not_called()
        assert sorted(seen) == [("A", None), ("B", None)]

    async def test_a_leg_priced_before_a_feed_gap_skips_the_whole_plan(
        self, session_factory, monkeypatch
    ):
        # The host just resumed from a suspend: B's last candle predates the
        # gap. Banking winners or parking stops on that price cannot be undone,
        # so the group decides nothing until B prints again.
        scheduler, profile, seen = self._scheduler(
            session_factory, monkeypatch, epics=("A",)
        )
        stale = datetime.now(UTC) - timedelta(hours=1)
        scheduler._buffer.add_candle("B", _candle(stale))
        await self._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        profile.explain_group.assert_not_called()
        assert sorted(seen) == [("A", None), ("B", None)]


class TestDayBook:
    """What the book has banked today — the figures the ``adaptive`` exit prices on.

    Opened once per monitor pass and handed to every position's close profile, so
    it must count today's real closes and nothing else, and it must keep the flat
    cuts out of the base they are budgeted against.
    """

    @staticmethod
    async def _add(session_factory, rows) -> None:
        async with session_factory() as session:
            for i, (state, day, euro, reason) in enumerate(rows, start=1):
                session.add(
                    Position(
                        id=i,
                        epic=f"E{i}",
                        epic_name=f"E{i}",
                        date=day,
                        direction="BUY",
                        state=state,
                        level_open=Decimal("1.10000"),
                        euro=None if euro is None else Decimal(str(euro)),
                        reason_close=reason,
                    )
                )
            await session.commit()

    async def test_sums_todays_closed_positions_only(self, session_factory):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        today = date.today()
        await self._add(
            session_factory,
            [
                (PositionState.CLOSE, today, "12.50", "follower"),
                (PositionState.CLOSE, today, "-4.00", "stop"),
                # Yesterday's result belongs to yesterday's budget.
                (PositionState.CLOSE, today - timedelta(days=1), "99.00", "follower"),
                # Still running: its P&L is not banked.
                (PositionState.OPEN, today, "50.00", None),
                # A phantom row whose order never confirmed at IG is not a trade.
                (PositionState.CLOSE, today, "7.00", "never_opened"),
            ],
        )

        async with session_factory() as session:
            book = await scheduler._open_day_book(session)
        assert book.realized_euro == pytest.approx(8.5)
        assert book.flat_cut_euro == 0.0

    async def test_flat_cuts_are_billed_apart_from_the_base(self, session_factory):
        """A cut must not lower the base it is budgeted against — else the budget
        shrinks with every cut and the series eats the whole banked gain."""
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        today = date.today()
        await self._add(
            session_factory,
            [
                (PositionState.CLOSE, today, "100.00", "follower"),
                (PositionState.CLOSE, today, "-7.40", "flat_cut"),
                (PositionState.CLOSE, today, "-12.15", "flat_cut"),
            ],
        )

        async with session_factory() as session:
            book = await scheduler._open_day_book(session)
        assert book.realized_euro == pytest.approx(100.0)
        assert book.flat_cut_euro == pytest.approx(19.55)
        # 20 % of 100 € minus the 19.55 € already spent.
        assert book.flat_cut_budget(0.20) == pytest.approx(0.45)

    async def test_no_closed_position_today_banks_nothing(self, session_factory):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        async with session_factory() as session:
            book = await scheduler._open_day_book(session)
        assert (book.realized_euro, book.flat_cut_euro) == (0.0, 0.0)


class TestDayBookOfACarriedBasket:
    """A basket carried overnight keeps the book of the day it was opened."""

    @staticmethod
    async def _book(session_factory, *, group_aware: bool) -> DayBook:
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        profile = MagicMock()
        profile.is_group_aware = group_aware
        scheduler._close_profile_obj = profile
        yesterday = date.today() - timedelta(days=1)
        await TestDayBook._add(
            session_factory,
            [
                # The leg the basket banked the day it opened.
                (PositionState.CLOSE, yesterday, "40.00", "basket_bank"),
                # The leg still running this morning.
                (PositionState.OPEN, yesterday, "-12.00", None),
            ],
        )
        async with session_factory() as session:
            rows = await session.scalars(
                select(Position).where(Position.state == PositionState.OPEN)
            )
            return await scheduler._open_day_book(session, rows.all())

    async def test_group_profile_reads_the_legs_open_day(self, session_factory):
        book = await self._book(session_factory, group_aware=True)

        assert book.realized_euro == pytest.approx(40.0)
        assert "basket_bank" in book.reasons

    async def test_per_position_profile_keeps_the_calendar_day(self, session_factory):
        book = await self._book(session_factory, group_aware=False)

        assert book.realized_euro == pytest.approx(0.0)


class TestDayBookConsumedInPass:
    """The flat-cut budget is spent as the pass runs, not re-offered to everyone.

    Two stagnating positions closing in the same monitor pass used to be
    authorised against the same opening figure, so together they cost twice what
    the budget allowed (observed live on 2026-08-28: two cuts at 10:07:02 for
    −27.88 € against a 16.82 € allowance).
    """

    async def test_a_close_is_charged_before_the_next_position_is_managed(
        self, session_factory, monkeypatch
    ):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        profile = MagicMock()
        profile.is_group_aware = False
        scheduler._close_profile_obj = profile
        for epic in ("A", "B"):
            scheduler._buffer.add_candle(epic, _candle(datetime.now(UTC)))

        async with session_factory() as session:
            for i, epic in enumerate(("A", "B"), start=1):
                session.add(
                    Position(
                        id=i,
                        epic=epic,
                        epic_name=epic,
                        date=date.today(),
                        direction="BUY",
                        state=PositionState.OPEN,
                        level_open=Decimal("1.10000"),
                    )
                )
            # Already banked today, with nothing spent on flat cuts yet.
            session.add(
                Position(
                    id=3,
                    epic="C",
                    epic_name="C",
                    date=date.today(),
                    direction="BUY",
                    state=PositionState.CLOSE,
                    level_open=Decimal("1.10000"),
                    euro=Decimal("100.00"),
                    reason_close="follower",
                )
            )
            await session.commit()

        seen: list[tuple[str, float, float]] = []

        async def _manage(position, current_bid, buf=None, *, day_book=None, **kw):
            seen.append((position.epic, day_book.realized_euro, day_book.flat_cut_euro))
            if position.epic == "A":
                position.state = PositionState.CLOSE
                position.reason_close = "flat_cut"
                position.euro = Decimal("-15.00")
                return True
            return False

        trading_stub = MagicMock()
        trading_stub.manage_position = AsyncMock(side_effect=_manage)
        monkeypatch.setattr(
            "src.core.scheduler.TradingService", lambda *a, **k: trading_stub
        )

        await scheduler._monitor_positions()

        assert seen == [("A", 100.0, 0.0), ("B", 100.0, 15.0)]


class TestCandleDrivenMonitoring:
    """Position management is triggered by data arrival, not by the clock.

    A candle is the only moment the price the close profile reads changes, so the
    feed drives the pass and the 30 s cron is only a heartbeat. What must hold: one
    pass per *wave* of candles (never one per epic — the group pre-pass needs the
    whole book in a single pass), the user's pause is honoured, and two triggers can
    never run two concurrent passes.
    """

    def _scheduler(self, session_factory, *, paused: bool = False) -> BotScheduler:
        sched = _make_scheduler(session_factory)
        sched._settings.monitor_debounce_seconds = 0.01  # real float, not a Mock
        sched._running = True
        job = SimpleNamespace(next_run_time=None if paused else datetime.now(UTC))
        sched._scheduler = MagicMock()
        sched._scheduler.get_job = MagicMock(return_value=job)
        return sched

    async def test_a_wave_of_candles_runs_exactly_one_pass(self, session_factory):
        sched = self._scheduler(session_factory)
        sched._monitor_positions = AsyncMock()

        for epic in ("A", "B", "C", "D"):  # one wave, ~40 epics in production
            sched.on_candle(epic, MagicMock())
        await asyncio.sleep(0.05)

        sched._monitor_positions.assert_awaited_once()

    async def test_a_later_wave_runs_its_own_pass(self, session_factory):
        sched = self._scheduler(session_factory)
        sched._monitor_positions = AsyncMock()

        sched.on_candle("A", MagicMock())
        await asyncio.sleep(0.05)
        sched.on_candle("A", MagicMock())
        await asyncio.sleep(0.05)

        assert sched._monitor_positions.await_count == 2

    async def test_a_paused_job_silences_the_candle_trigger(self, session_factory):
        # Pausing "Monitor Positions" on the dashboard must stop the event-driven
        # path too, or the toggle would quietly stop meaning anything.
        sched = self._scheduler(session_factory, paused=True)
        sched._monitor_positions = AsyncMock()

        sched.on_candle("A", MagicMock())
        await asyncio.sleep(0.05)

        sched._monitor_positions.assert_not_awaited()

    async def test_pausing_during_the_debounce_cancels_the_pass(self, session_factory):
        sched = self._scheduler(session_factory)
        sched._monitor_positions = AsyncMock()

        sched.on_candle("A", MagicMock())
        sched._scheduler.get_job.return_value = SimpleNamespace(next_run_time=None)
        await asyncio.sleep(0.05)

        sched._monitor_positions.assert_not_awaited()

    async def test_a_pass_in_flight_makes_a_new_trigger_a_no_op(self, session_factory):
        # Skipping, not queueing: the running pass is already reading the data the
        # new trigger would read, and two concurrent passes could both push a stop.
        sched = self._scheduler(session_factory)
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def slow_pass():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()

        sched._monitor_positions_pass = slow_pass
        first = asyncio.ensure_future(sched._monitor_positions())
        await started.wait()

        await sched._monitor_positions()  # cron heartbeat lands mid-pass
        assert calls == 1

        release.set()
        await first
        await sched._monitor_positions()  # free again
        assert calls == 2

    def test_the_listener_is_registered_only_when_streaming_is_on(
        self, session_factory
    ):
        sched = _make_scheduler(session_factory)
        sched._register_candle_listener()  # streaming is None — must not raise

        streaming = MagicMock()
        sched._streaming = streaming
        sched._settings.monitor_debounce_seconds = 2.0
        sched._register_candle_listener()

        streaming.add_candle_listener.assert_called_once_with(sched.on_candle)

        # Idempotent: a second start() must not subscribe twice (two passes per wave)
        sched._register_candle_listener()
        streaming.add_candle_listener.assert_called_once()


class TestWarmupCapacityWarning:
    """A strategy needing more history than the buffer holds must say so.

    The buffer window is a hard ceiling on every lookback, and exceeding it is
    silent: the strategy just runs on a truncated window, which is indistinguishable
    from it merely underperforming.
    """

    def _scheduler(self, session_factory, *, warmup: int, capacity: int):
        sched = _make_scheduler(session_factory)
        sched._buffer = PriceBuffer(max_candles=capacity)
        sched._strategy = SimpleNamespace(name="open_stub", warmup=warmup)
        return sched

    def test_warns_when_the_warmup_exceeds_capacity(self, session_factory, caplog):
        sched = self._scheduler(session_factory, warmup=300, capacity=200)
        with caplog.at_level(logging.WARNING):
            sched._warn_if_warmup_exceeds_buffer()
        assert "TRUNCATED" in caplog.text
        assert "300" in caplog.text

    def test_silent_when_the_buffer_is_big_enough(self, session_factory, caplog):
        sched = self._scheduler(session_factory, warmup=180, capacity=200)
        with caplog.at_level(logging.WARNING):
            sched._warn_if_warmup_exceeds_buffer()
        assert caplog.text == ""


class TestRealizedPnlToday:
    """Euros banked today — the fuel of the entry risk ladder.

    Deliberately mirrors the dashboard's daily P&L tile: the two must never
    disagree about what the day has earned, since one drives the ladder and the
    other is what the user reads.
    """

    async def test_zero_on_a_day_with_no_close(self, session_factory):
        async with session_factory() as session:
            assert await BotScheduler._realized_pnl_today(session) == 0.0

    async def test_sums_todays_closed_positions_only(self, session_factory):
        async with session_factory() as session:
            session.add_all(
                [
                    Position(
                        epic="WIN",
                        epic_name="WIN",
                        date=date.today(),
                        state=PositionState.CLOSE,
                        euro=Decimal("120.500"),
                    ),
                    Position(
                        epic="LOSS",
                        epic_name="LOSS",
                        date=date.today(),
                        state=PositionState.CLOSE,
                        euro=Decimal("-40.500"),
                    ),
                    # Still open: a paper gain is not banked and must not unlock
                    # a bigger rung.
                    Position(
                        epic="OPEN",
                        epic_name="OPEN",
                        date=date.today(),
                        state=PositionState.OPEN,
                        euro=Decimal("500.000"),
                    ),
                    # Yesterday's result belongs to yesterday's ladder.
                    Position(
                        epic="OLD",
                        epic_name="OLD",
                        date=date.today() - timedelta(days=1),
                        state=PositionState.CLOSE,
                        euro=Decimal("900.000"),
                    ),
                ]
            )
            await session.commit()
        async with session_factory() as session:
            assert await BotScheduler._realized_pnl_today(session) == pytest.approx(
                80.0
            )

    async def test_ignores_never_opened_phantoms(self, session_factory):
        # Provisional rows whose order never confirmed at IG are not trades, so
        # their (always 0 €) result must not count as a closed position either.
        async with session_factory() as session:
            session.add_all(
                [
                    Position(
                        epic="REAL",
                        epic_name="REAL",
                        date=date.today(),
                        state=PositionState.CLOSE,
                        euro=Decimal("30.000"),
                    ),
                    Position(
                        epic="PHANTOM",
                        epic_name="PHANTOM",
                        date=date.today(),
                        state=PositionState.CLOSE,
                        euro=Decimal("-99.000"),
                        reason_close="never_opened",
                    ),
                ]
            )
            await session.commit()
        async with session_factory() as session:
            assert await BotScheduler._realized_pnl_today(session) == pytest.approx(
                30.0
            )

    async def test_falls_back_to_the_levels_when_euro_is_missing(self, session_factory):
        async with session_factory() as session:
            session.add(
                Position(
                    epic="LEGACY",
                    epic_name="LEGACY",
                    date=date.today(),
                    state=PositionState.CLOSE,
                    level_open=Decimal("100.00000"),
                    level_close=Decimal("102.00000"),
                    euro_per_point=Decimal("5.000000"),
                )
            )
            await session.commit()
        async with session_factory() as session:
            assert await BotScheduler._realized_pnl_today(session) == pytest.approx(
                10.0
            )


class TestRiskEstimates:
    """Pricing a candidate in euros before it is opened — the ladder's input.

    The estimate must reproduce the open path: the composed close profile's stop,
    floored by IG's padded minimum stop distance, converted with the epic's
    euro-per-point. Anything missing yields ``None`` — never a cheap-looking 0.
    """

    def _scheduler(self, *, stop_level: float, markets: list[MarketInfo]):
        sched = _make_scheduler(MagicMock())
        sched._tradable_markets = markets
        sched._close_profile_obj = SimpleNamespace(
            initial_plan=lambda **kwargs: SimpleNamespace(stop_level=stop_level)
        )
        return sched

    def _ranked(self, epic: str, bid: float = 100.0):
        buf = EpicBuffer(epic=epic, max_candles=10)
        buf.add(
            Candle(
                timestamp=datetime.now(UTC),
                bid_open=bid,
                bid_close=bid,
                bid_high=bid,
                bid_low=bid,
                offer_open=bid + 0.5,
                offer_close=bid + 0.5,
                offer_high=bid + 0.5,
                offer_low=bid + 0.5,
            )
        )
        return [(EntryIntent(epic=epic, direction="BUY", score=1.0), buf)]

    def _market(self, epic: str, **overrides) -> MarketInfo:
        defaults = dict(
            epic=epic,
            name=epic,
            bid=100.0,
            offer=100.5,
            spread_ratio=0.005,
            dealing_enabled=True,
            status="TRADEABLE",
            euro_per_point=4.0,
            stop_loss_eur=1.0,
        )
        return MarketInfo(**{**defaults, **overrides})

    def test_prices_the_strategy_stop(self):
        # Stop 3 points below a bid of 100, at 4 €/point -> a 12 € stop-out.
        sched = self._scheduler(stop_level=97.0, markets=[self._market("A")])
        risks = sched._risk_estimates(
            self._ranked("A"), TradeConfig(stop_min_distance_margin=0.15)
        )
        assert risks["A"] == pytest.approx(12.0)

    def test_floored_by_igs_padded_minimum_stop(self):
        # The strategy wants a 0.1-point stop (0.4 €), but IG's minimum costs 20 €
        # and the open path pads it by 15 % — the real risk is 23 €, not 0.4 €.
        sched = self._scheduler(
            stop_level=99.9, markets=[self._market("A", stop_loss_eur=20.0)]
        )
        risks = sched._risk_estimates(
            self._ranked("A"), TradeConfig(stop_min_distance_margin=0.15)
        )
        assert risks["A"] == pytest.approx(23.0)

    def test_unknown_euro_per_point_yields_none(self):
        sched = self._scheduler(
            stop_level=97.0, markets=[self._market("A", euro_per_point=None)]
        )
        risks = sched._risk_estimates(self._ranked("A"), TradeConfig())
        assert risks["A"] is None

    def test_unknown_market_yields_none(self):
        sched = self._scheduler(stop_level=97.0, markets=[])
        risks = sched._risk_estimates(self._ranked("A"), TradeConfig())
        assert risks["A"] is None

    def test_a_raising_stop_policy_does_not_break_the_selection(self):
        sched = self._scheduler(stop_level=97.0, markets=[self._market("A")])

        def boom(**kwargs):
            raise ValueError("no stop for this curve")

        sched._close_profile_obj = SimpleNamespace(initial_plan=boom)
        risks = sched._risk_estimates(self._ranked("A"), TradeConfig())
        assert risks["A"] is None


class TestMarketCatalogCrawl:
    """The manual catalog crawl: delegation, run stamping and re-entrancy."""

    @staticmethod
    def _progress(*, complete: bool):
        """A crawl snapshot with (or without) a fully drained frontier."""
        from src.markets.catalog_crawler import CatalogProgress

        return CatalogProgress(
            running=False,
            nodes_total=42,
            nodes_pending=0 if complete else 7,
            nodes_done=42 if complete else 35,
            nodes_error=0,
            markets=3000,
            nodes_visited=42 if complete else 35,
            markets_added=3000,
            started_at=datetime(2026, 9, 8, 21, 0, tzinfo=UTC),
            finished_at=datetime(2026, 9, 8, 23, 30, tzinfo=UTC),
            last_error="" if complete else "quota",
        )

    async def _job_run(self, session_factory) -> JobPreference | None:
        async with session_factory() as session:
            return await session.get(JobPreference, "crawl_market_catalog")

    async def test_complete_crawl_stamps_the_job_run(self, session_factory):
        sched = _make_scheduler(session_factory)
        sched._catalog_crawler = SimpleNamespace(
            is_running=False,
            crawl=AsyncMock(return_value=self._progress(complete=True)),
        )

        await sched.trigger_crawl_market_catalog()

        assert (await self._job_run(session_factory)) is not None

    async def test_interrupted_crawl_is_not_stamped(self, session_factory):
        """A partial catalog must never look like a finished one."""
        sched = _make_scheduler(session_factory)
        sched._catalog_crawler = SimpleNamespace(
            is_running=False,
            crawl=AsyncMock(return_value=self._progress(complete=False)),
        )

        await sched.trigger_crawl_market_catalog()

        assert (await self._job_run(session_factory)) is None

    async def test_second_trigger_while_running_is_ignored(self, session_factory):
        sched = _make_scheduler(session_factory)
        crawl = AsyncMock(return_value=self._progress(complete=True))
        sched._catalog_crawler = SimpleNamespace(is_running=True, crawl=crawl)

        await sched.trigger_crawl_market_catalog()

        crawl.assert_not_awaited()

    async def test_crawl_failure_is_contained(self, session_factory):
        """The action must never bubble an exception into the background task."""
        sched = _make_scheduler(session_factory)
        sched._catalog_crawler = SimpleNamespace(
            is_running=False, crawl=AsyncMock(side_effect=RuntimeError("ig down"))
        )

        await sched.trigger_crawl_market_catalog()

        assert (await self._job_run(session_factory)) is None


class TestBasketLockLegs:
    """The monitor hands each leg its own close or stop from a locked book."""

    async def test_each_leg_gets_its_own_decision(self, session_factory, monkeypatch):
        import src.core.scheduler as scheduler_module

        report = TestBasketGroupClose._report(
            armed=True,
            total_euro=48.0,
            close_only=False,
            plan={2: 96.0},
            close_plan={1: "basket_bank"},
            floor_euro=31.5,
            phase="bank",
        )
        scheduler, _profile, seen = TestBasketGroupClose()._scheduler(
            session_factory, monkeypatch, report
        )
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        # The winner closes with its own reason; the loser only gets a stop.
        assert sorted(seen) == [("A", "basket_bank"), ("B", None)]
        calls = scheduler_module.TradingService().manage_position.call_args_list
        tightened = {c.args[0].epic: c.kwargs["group_tighten"] for c in calls}
        assert tightened == {"A": None, "B": 96.0}
        # The dashboard shows the floor of a locked book, not its live total.
        assert scheduler.group_book.total_euro == 31.5
        assert scheduler.signals.as_dicts() == []


class TestBasketGuardLegs:
    """The monitor reads the trend, hands it over and records each verdict."""

    @staticmethod
    def _guard_report(**fields) -> GroupPlanReport:
        values = {
            "total_euro": -12.0,
            "close_only": False,
            "phase": "guard",
            "plan": {1: 1.05},
            "close_plan": {2: "basket_guard"},
            "guard_marks": {1: "stop", 2: "cut"},
            "guard_stops": {1: 1.05},
        }
        values.update(fields)
        return TestBasketGroupClose._report(**values)

    async def test_the_verdicts_are_written_on_the_legs(
        self, session_factory, monkeypatch
    ):
        scheduler, _profile, seen = TestBasketGroupClose()._scheduler(
            session_factory, monkeypatch, self._guard_report()
        )
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        async with session_factory() as session:
            rows = (await session.scalars(select(Position).order_by(Position.id))).all()
        assert [row.basket_guard for row in rows] == ["stop", "cut"]
        # The stop level is frozen with its verdict; a cut carries none.
        assert [row.basket_guard_stop for row in rows] == [Decimal("1.05000"), None]
        # The cut leg closes with its own reason; the other only gets a stop.
        assert sorted(seen) == [("A", None), ("B", "basket_guard")]

    async def test_nothing_is_sent_on_a_verdict_that_could_not_be_recorded(
        self, session_factory, monkeypatch
    ):
        scheduler, _profile, seen = TestBasketGroupClose()._scheduler(
            session_factory, monkeypatch, self._guard_report()
        )
        scheduler._record_guard_marks = AsyncMock(return_value=False)
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        # No stop moved, no leg closed: the pass ended before managing them.
        assert seen == []

    async def test_a_failed_write_is_rolled_back(self, session_factory):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        session = MagicMock()
        session.commit = AsyncMock(side_effect=RuntimeError("database is locked"))
        session.rollback = AsyncMock()
        leg = SimpleNamespace(id=1, epic="A", direction="BUY", euro=0, euro_min=0)

        recorded = await scheduler._record_guard_marks(
            session, self._guard_report(), [(leg, 1.0, None)], {}
        )

        assert recorded is False
        session.rollback.assert_awaited_once()

    async def test_a_leg_not_judged_keeps_no_verdict(
        self, session_factory, monkeypatch
    ):
        scheduler, _profile, _seen = TestBasketGroupClose()._scheduler(
            session_factory,
            monkeypatch,
            self._guard_report(guard_marks={}, close_plan={}),
        )
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()

        async with session_factory() as session:
            rows = (await session.scalars(select(Position))).all()
        assert [row.basket_guard for row in rows] == [None, None]

    async def test_the_trend_is_looked_up_for_the_legs_that_want_it(
        self, session_factory, monkeypatch
    ):
        scheduler, profile, _seen = TestBasketGroupClose()._scheduler(
            session_factory, monkeypatch, TestBasketGroupClose._report()
        )
        recent = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
        earlier = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
        profile.wants_trend = MagicMock(side_effect=lambda p, now: p.epic == "A")
        day_before = earlier - timedelta(days=1)
        profile.trend_lookup = MagicMock(
            return_value=(recent, (earlier, day_before), timedelta(minutes=30))
        )
        profile.market_trend = MagicMock(side_effect=lambda a, b: (a - b) / b)
        # Nothing was recorded a week ago: the day before stands in for it.
        prices = {recent: 102.0, earlier: None, day_before: 100.0}
        scheduler._candle_store.mid_near = AsyncMock(
            side_effect=lambda epic, at, tol: prices[at]
        )
        await TestGroupStopPrePass._add_positions(session_factory, ("A", "B"))

        await scheduler._monitor_positions()
        await scheduler._monitor_positions()

        trends = {
            c.args[0].epic: c.kwargs["trend"]
            for c in profile.group_member.call_args_list
        }
        assert trends == {"A": pytest.approx(0.02), "B": None}
        # Three reads, once: the second pass is served from the day's cache.
        assert scheduler._candle_store.mid_near.await_count == 3

    async def test_a_trend_asked_before_todays_reference_is_not_remembered(
        self, session_factory
    ):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
        recent = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
        profile = MagicMock()
        profile.trend_lookup = MagicMock(
            return_value=(recent, (recent - timedelta(days=7),), timedelta(minutes=30))
        )
        scheduler._close_profile_obj = profile
        scheduler._candle_store.mid_near = AsyncMock(return_value=None)

        assert await scheduler._market_trend("A", now) is None
        assert scheduler._trend_cache == {}
        scheduler._candle_store.mid_near.assert_not_awaited()

    async def test_no_trend_without_a_candle_store(self, session_factory):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._candle_store = None
        profile = MagicMock()
        profile.trend_lookup = MagicMock(
            return_value=(
                datetime.now(UTC),
                (datetime.now(UTC),),
                timedelta(minutes=30),
            )
        )
        scheduler._close_profile_obj = profile

        assert await scheduler._market_trend("A", datetime.now(UTC)) is None


class TestRollingSelectReadsThePresent:
    """The rolling selector ranks live buffers only, and picks one at a time.

    2026-11-19: the watched list was re-picked at 08:00 and the markets coming
    back still held the candles of the previous morning, ending inside the
    basket's 10:00-11:00 window — the basket was opened at 08:00 on yesterday's
    prices. 2026-11-18: the broker refused the first market and the basket
    stayed at two because the ranking had been cut to three beforehand.
    """

    _scheduler = TestCrossEpicFilter._scheduler

    async def test_a_buffer_that_stopped_printing_is_not_ranked(
        self, session_factory, monkeypatch
    ):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        stale = scheduler._buffer.get("E0")
        shift = timedelta(minutes=30)
        for candle in stale.candles:
            candle.timestamp -= shift

        await scheduler._select_and_open()

        assert "E0" not in opened
        assert opened[0] == "E1"

    async def test_yesterdays_buffer_is_emptied(self, session_factory, monkeypatch):
        scheduler, _ = self._scheduler(session_factory, monkeypatch)
        for candle in scheduler._buffer.get("E0").candles:
            candle.timestamp -= timedelta(hours=22)

        scheduler._drop_outdated_buffers()

        assert len(scheduler._buffer.get("E0") or []) == 0
        assert len(scheduler._buffer.get("E1")) > 0

    async def test_a_fresh_candle_does_not_keep_yesterdays_ones(
        self, session_factory, monkeypatch
    ):
        # The market came back and printed before the tick: the newest candle
        # is live, the 5 before it are from the previous stay.
        scheduler, _ = self._scheduler(session_factory, monkeypatch)
        candles = scheduler._buffer.get("E0").candles
        for candle in list(candles)[:5]:
            candle.timestamp -= timedelta(hours=22)
        kept = len(candles) - 5

        scheduler._drop_outdated_buffers()

        assert len(scheduler._buffer.get("E0")) == kept

    async def test_a_market_the_broker_refused_is_not_tried_again_today(
        self, session_factory, monkeypatch
    ):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        scheduler._strategy.concurrent_positions = 1
        scheduler.open_epic_guarded = AsyncMock(return_value=(None, None))

        await scheduler._select_and_open()
        first = scheduler.open_epic_guarded.await_count
        await scheduler._select_and_open()

        assert first == 8  # every candidate tried once, all bounced
        assert scheduler.open_epic_guarded.await_count == first

    async def test_missing_stream_references_are_fetched(self, session_factory):
        streaming = MagicMock()
        streaming.unverified_epics = MagicMock(return_value=["A"])
        scheduler = _streaming_scheduler(session_factory, streaming)
        market = _market("A")
        market.bid = 2.5
        scheduler._scanner.get_all_market_infos = AsyncMock(return_value=[market])

        await scheduler._ensure_stream_references()
        await scheduler._ensure_stream_references()  # throttled: one fetch

        scheduler._scanner.get_all_market_infos.assert_awaited_once_with(["A"])
        streaming.set_reference_prices.assert_called_once_with({"A": 2.5})

    async def test_a_short_silence_keeps_its_history(
        self, session_factory, monkeypatch
    ):
        scheduler, _ = self._scheduler(session_factory, monkeypatch)
        before = len(scheduler._buffer.get("E0"))
        for candle in scheduler._buffer.get("E0").candles:
            candle.timestamp -= timedelta(minutes=45)

        scheduler._drop_outdated_buffers()

        assert len(scheduler._buffer.get("E0")) == before

    async def test_a_refused_order_is_replaced_by_the_next_pick(
        self, session_factory, monkeypatch
    ):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        accept = scheduler.open_epic_guarded.side_effect

        async def _open(trading, intent, buf, **kwargs):
            if intent.epic == "E1":
                opened.append("E1 refused")
                return None, None  # the broker bounced the order
            return await accept(trading, intent, buf, **kwargs)

        scheduler.open_epic_guarded = AsyncMock(side_effect=_open)

        await scheduler._select_and_open()

        assert opened == ["E0", "E1 refused", "E2", "E3", "E4", "E5"]

    async def test_the_strategy_chooses_each_pick_from_what_was_opened(
        self, session_factory, monkeypatch
    ):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        calls: list[tuple[list[str], list[str]]] = []

        def _next_pick(remaining, taken):
            calls.append(([i.epic for i, _ in remaining], [i.epic for i, _ in taken]))
            return remaining[-1] if remaining and len(taken) < 2 else None

        scheduler._strategy.next_pick = _next_pick

        await scheduler._select_and_open()

        assert opened == ["E7", "E6"]
        assert calls[1] == ([f"E{i}" for i in range(7)], ["E7"])
        assert calls[2][1] == ["E7", "E6"]

    async def test_the_size_hint_becomes_the_quantity_multiplier(
        self, session_factory, monkeypatch
    ):
        scheduler, _ = self._scheduler(session_factory, monkeypatch)
        hints = {"E0": 5.6, "E1": 0.2}
        scheduler._strategy.evaluate = MagicMock(
            side_effect=lambda epic, buf: EntryIntent(
                epic=epic,
                direction="BUY",
                score=float(8 - int(epic[1:])),
                size_hint=hints.get(epic, 1.0),
            )
        )

        await scheduler._select_and_open()

        sent = {
            call.args[1].epic: call.kwargs["quantity_multiplier"]
            for call in scheduler.open_epic_guarded.await_args_list
        }
        assert sent["E0"] == 6
        assert sent["E1"] == 1  # never below one minimum deal size
        assert sent["E2"] == 1

    async def test_the_wallet_gate_counts_the_multiplied_margin(
        self, session_factory, monkeypatch
    ):
        scheduler, opened = self._scheduler(session_factory, monkeypatch)
        scheduler._account_available_funds = AsyncMock(return_value=500.0)
        scheduler._strategy.evaluate = MagicMock(
            side_effect=lambda epic, buf: EntryIntent(
                epic=epic,
                direction="BUY",
                score=float(8 - int(epic[1:])),
                size_hint=6.0 if epic == "E0" else 1.0,
            )
        )

        await scheduler._select_and_open()

        # 6 x 100 € of margin does not fit in the 450 € spendable; one does.
        assert "E0" not in opened
        assert opened[0] == "E1"


class TestStreamReferencePrices:
    async def test_the_refresh_hands_the_snapshot_bids_to_the_stream(
        self, session_factory
    ):
        settings = MagicMock()
        settings.strategy_hour_close = 17
        settings.streaming_max_epics = 40
        settings.epic_risk_tiers_enabled = False
        settings.epic_follow_closed_max = 0
        streaming = MagicMock()
        streaming.set_epics = AsyncMock()
        scheduler = BotScheduler(
            settings=settings,
            client=MagicMock(),
            buffer=MagicMock(),
            market_data=MagicMock(),
            recorder=MagicMock(),
            epics=["A", "B"],
            session_factory=session_factory,
            candle_store=MagicMock(),
            streaming=streaming,
        )
        ma, mb = _market("A"), _market("B")
        ma.bid, mb.bid = 1.30987, 0.0
        scheduler._scanner.get_all_market_infos = AsyncMock(return_value=[ma, mb])
        scheduler._scanner.select_tradable = MagicMock(return_value=[ma, mb])
        scheduler._scanner.select_diversified_subset = MagicMock(return_value=[ma, mb])
        scheduler._scanner.get_non_tradable_reasons = MagicMock(return_value={})
        scheduler._persist_epic_enrichment = AsyncMock()
        scheduler._persist_tradable_flags = AsyncMock()

        await scheduler._refresh_tradable_epics()

        streaming.set_reference_prices.assert_called_once_with({"A": 1.30987})


class TestNotifyKeepsTheSize:
    async def test_the_signal_carries_the_multiplier(self, session_factory):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        scheduler._settings.open_mode = "notify"
        scheduler._strategy = SimpleNamespace(name="open_basket")
        trading = MagicMock()
        trading.can_open_intent = AsyncMock(return_value=(True, None))
        intent = EntryIntent(epic="E", direction="SELL", score=1.0)

        _, reason = await scheduler.open_epic_guarded(
            trading, intent, None, quantity_multiplier=6
        )

        assert reason == NOTIFY_REFUSAL
        assert scheduler.signals.pending_size("E", "sell") == 6
        assert scheduler.signals.pending_size("E", "BUY") == 1
        assert scheduler.signals.pending_size("OTHER", "SELL") == 1


class TestBuffersOnTheDealingScale:
    """A buffer rehydrated from rows stored on the feed's scale is corrected."""

    def _scheduler(self, session_factory):
        scheduler = _streaming_scheduler(session_factory, MagicMock())
        base = datetime.now(UTC) - timedelta(minutes=4)
        for i, bid in enumerate((13098.7, 13100.2, 1.31005, 1.31010)):
            scheduler._buffer.add_candle(
                "GBPUSD", _candle(base + timedelta(minutes=i), bid=bid)
            )
        return scheduler

    async def test_each_candle_is_measured_on_its_own(self, session_factory):
        scheduler = self._scheduler(session_factory)
        scheduler._reference_prices = {"GBPUSD": 1.30997}

        scheduler._buffers_to_dealing_scale(["GBPUSD", "UNKNOWN"])

        closes = scheduler._buffer.get("GBPUSD").bid_closes
        assert closes == pytest.approx([1.30987, 1.31002, 1.31005, 1.31010])

    async def test_without_a_reference_nothing_moves(self, session_factory):
        scheduler = self._scheduler(session_factory)

        scheduler._buffers_to_dealing_scale(["GBPUSD"])

        assert scheduler._buffer.get("GBPUSD").bid_closes[0] == 13098.7


class TestSessionHoursRefresh:
    """The daily market closes are learned from the candle store, never IG."""

    async def test_refresh_learns_the_closes_from_the_candle_minutes(
        self, session_factory
    ):
        scheduler = _make_scheduler(session_factory)
        day = 29_000 * 1440  # an arbitrary UTC midnight, in epoch minutes
        always_on = [day + d * 1440 + m for d in range(4) for m in range(360, 1380)]
        minutes = {f"BG.{i}": list(always_on) for i in range(3)}
        minutes["COCOA"] = [
            day + d * 1440 + m for d in range(4) for m in range(600, 1110)
        ]
        scheduler._candle_store.candle_minutes = AsyncMock(return_value=minutes)

        await scheduler._refresh_session_hours()

        (close,) = scheduler.session_hours.closes("COCOA")
        assert close.minute_utc == 18 * 60 + 30
        assert scheduler.session_hours.learned_at is not None

    async def test_a_failed_refresh_keeps_the_previous_result(self, session_factory):
        from src.markets.session_hours import SessionClose

        scheduler = _make_scheduler(session_factory)
        known = {"COCOA": (SessionClose(18 * 60 + 30, 5),)}
        scheduler.session_hours.update(known)
        scheduler._candle_store.candle_minutes = AsyncMock(
            side_effect=RuntimeError("disk gone")
        )

        await scheduler._refresh_session_hours()

        assert scheduler.session_hours.closes("COCOA") == known["COCOA"]


class TestPublishedMarketHours:
    """IG's published hours are read from the local reference file."""

    def _write(self, tmp_path, epics: dict):
        import json

        path = tmp_path / "market_hours.json"
        path.write_text(
            json.dumps(
                {"as_of": "2026-10-12", "timezone": "Europe/Paris", "epics": epics}
            ),
            encoding="utf-8",
        )
        return str(path)

    def _cocoa(self) -> dict:
        return {
            "COCOA": {
                "label": "cocoa",
                "sessions": [{"open": "10:45", "close": "19:30"}],
            }
        }

    async def test_refresh_loads_the_file(self, session_factory, tmp_path):
        scheduler = _make_scheduler(session_factory)
        scheduler._settings.market_hours_file = self._write(tmp_path, self._cocoa())
        scheduler._candle_store.candle_minutes = AsyncMock(return_value={})

        await scheduler._refresh_session_hours()

        assert scheduler.market_hours.schedule("COCOA") is not None
        assert scheduler.market_hours.schedule("OTHER") is None

    async def test_a_broken_file_keeps_the_previous_table(
        self, session_factory, tmp_path, caplog
    ):
        scheduler = _make_scheduler(session_factory)
        scheduler._settings.market_hours_file = self._write(tmp_path, self._cocoa())
        scheduler._load_market_hours()
        (tmp_path / "market_hours.json").write_text("{broken", encoding="utf-8")

        with caplog.at_level("ERROR"):
            scheduler._load_market_hours()

        assert scheduler.market_hours.schedule("COCOA") is not None
        assert "Published market hours not loaded" in caplog.text

    async def test_no_configured_file_leaves_the_table_empty(self, session_factory):
        # A stub settings object (MagicMock attribute, not a path) is tolerated.
        scheduler = _make_scheduler(session_factory)

        scheduler._load_market_hours()

        assert len(scheduler.market_hours) == 0

    async def test_a_learned_close_the_file_does_not_explain_is_logged(
        self, session_factory, tmp_path, caplog
    ):
        scheduler = _make_scheduler(session_factory)
        scheduler._settings.market_hours_file = self._write(tmp_path, self._cocoa())
        day = 29_000 * 1440
        always_on = [day + d * 1440 + m for d in range(4) for m in range(360, 1380)]
        minutes = {f"BG.{i}": list(always_on) for i in range(3)}
        # Candles stop at 15:00 UTC every day; the file says 19:30 Paris.
        minutes["COCOA"] = [
            day + d * 1440 + m for d in range(4) for m in range(600, 900)
        ]
        scheduler._candle_store.candle_minutes = AsyncMock(return_value=minutes)

        with caplog.at_level("WARNING"):
            await scheduler._refresh_session_hours()

        assert "Market hours disagree — COCOA" in caplog.text
