"""Dashboard data gathering and pure display helpers (no HTML markup)."""

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import Request
from sqlalchemy import select

from src.core.api_queue import Priority
from src.core.reading import CurveReading
from src.markets.market_hours import MarketHours, MarketSchedule
from src.markets.session_hours import SessionHours
from src.models.day import Day
from src.models.epic import Epic
from src.models.position import Position, PositionState
from src.utils.tools import euro_per_point, euro_per_point_for_one_buy

logger = logging.getLogger(__name__)

_PARIS = ZoneInfo("Europe/Paris")

# How long a fetched account balance stays fresh. The dashboard polls every 1 s;
# caching the balance bounds the background ``GET /accounts`` refresh to once per
# TTL (the figure barely moves between polls).
_BALANCE_TTL = timedelta(seconds=15)

# How long a fetched spread cost stays fresh. Unlike contract size or currency,
# the dealing spread does move intraday (it widens around the open/close and on
# news), so we refresh it on a short cadence rather than memoizing it for long —
# while still keeping it off the 1 s poll's critical path.
_SPREAD_COST_TTL = timedelta(seconds=60)
# IG caps ``GET /markets?epics=`` at 50 epics per call.
_MARKET_BATCH_SIZE = 50


def _to_float_or_none(value: object) -> float | None:
    """Best-effort float conversion; ``None`` when the value is missing/invalid."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fetch_account_balance(request: Request) -> dict | None:
    """Return the cached account balance, refreshing it in the background.

    Shape (from IG ``GET /accounts`` v1): ``{"balance", "deposit", "profitLoss",
    "available"}``. This is a NON-BLOCKING read: the dashboard poll must never
    ``await`` an external IG call (it would stall the whole fragments endpoint —
    and the queue view it renders — whenever the queue is busy or rate-limited).
    When the cached value is stale, a fire-and-forget refresh is scheduled and
    the last known value is returned immediately; the fresh figure lands on a
    later poll.
    """
    app_state = request.app.state
    cached = getattr(app_state, "account_balance", None)
    fetched_at = getattr(app_state, "account_balance_at", None)
    now = datetime.now(UTC)
    fresh = (
        cached is not None
        and fetched_at is not None
        and now - fetched_at < _BALANCE_TTL
    )
    if not fresh:
        _schedule_account_balance_refresh(app_state)
    return cached


def _schedule_account_balance_refresh(app_state) -> None:
    """Spawn a background ``GET /accounts`` refresh, deduplicated.

    A single in-flight refresh is allowed at a time (guarded by the
    ``account_balance_refreshing`` flag) so the 1 s poll cadence can't pile up
    duplicate balance fetches in the queue.
    """
    api_queue = getattr(app_state, "api_queue", None)
    if api_queue is None or getattr(app_state, "account_balance_refreshing", False):
        return
    app_state.account_balance_refreshing = True
    asyncio.create_task(_refresh_account_balance(app_state, api_queue))


async def force_account_balance_refresh(app_state) -> dict | None:
    """Refresh the account balance now and return it (manual resync button).

    Unlike :func:`_fetch_account_balance` — the non-blocking poll read that only
    ever schedules a background refresh — this awaits the ``GET /accounts`` call
    so the caller (the wallet "resync" endpoint) can return the fresh figure in
    the same response. It is a user-triggered action, not the 1 s poll, so
    awaiting the queue here is safe.
    """
    api_queue = getattr(app_state, "api_queue", None)
    if api_queue is None:
        return None
    await _refresh_account_balance(app_state, api_queue)
    return getattr(app_state, "account_balance", None)


async def _refresh_account_balance(app_state, api_queue) -> None:
    """Fetch the balance via the queue and update the in-memory cache."""
    try:
        data = await api_queue.get(
            "/accounts",
            version=1,
            suppress_error_logging=True,
            label="dashboard: account balance",
        )
        account_id = getattr(app_state.settings, "ig_account_id", None)
        accounts = data.get("accounts", []) if isinstance(data, dict) else []
        balance: dict | None = None
        for account in accounts:
            if account.get("accountId") == account_id:
                balance = account.get("balance")
                break
        if balance is None and accounts:
            # Configured id absent from the response — fall back to first account.
            balance = accounts[0].get("balance")
        app_state.account_balance = balance
        app_state.account_balance_at = datetime.now(UTC)
    except Exception as exc:
        logger.debug("Background balance refresh failed: %s", exc)
    finally:
        app_state.account_balance_refreshing = False


def _spread_map(
    request: Request, epics: list[str]
) -> dict[str, dict[str, float | None]]:
    """Return the cached dealing spread of ``epics`` as ``{epic: {points, euro}}``.

    ``euro`` is ``(offer - bid) * euro_per_point(minDealSize, currency)`` — what a
    single minimum-size round trip pays away to the broker's spread, the simplest
    gauge of how expensive a market is to trade — and ``points`` is the raw
    ``offer - bid`` price distance it comes from. The bid/offer used is the live
    dealing spread from the market ``snapshot``, NOT the historical-candle close
    (whose bid and offer are often equal, which is where the misleading ``0`` came
    from). ``euroPerPoint`` is the €/point of the position a real open would take
    (``euro_per_point_for_one_buy``: integer min size, floored at 1), so the chart
    can label its price scale with the P&L of a fresh position.

    The dealing spread and the contract details live in IG market details, not in
    the price buffer. Like the balance, this is a NON-BLOCKING read: stale/missing
    epics trigger a fire-and-forget batched ``GET /markets`` refresh and the poll
    returns whatever is already cached.
    """
    app_state = request.app.state
    cache: dict[str, tuple[datetime, float, float, float | None]] = getattr(
        app_state, "spread_cost_cache", {}
    )
    app_state.spread_cost_cache = cache
    now = datetime.now(UTC)
    stale = [
        e for e in epics if e not in cache or now - cache[e][0] >= _SPREAD_COST_TTL
    ]
    if stale:
        _schedule_spread_cost_refresh(app_state, stale)
    return {
        e: {"euro": cache[e][1], "points": cache[e][2], "euroPerPoint": cache[e][3]}
        for e in epics
        if e in cache
    }


def _spread_cost_map(request: Request, epics: list[str]) -> dict[str, float]:
    """Return cached ``{epic: euro cost of crossing the spread once at min size}``."""
    return {e: v["euro"] for e, v in _spread_map(request, epics).items()}


def _schedule_spread_cost_refresh(app_state, stale: list[str]) -> None:
    """Spawn a background batched ``GET /markets`` refresh for stale epics.

    Epics already being fetched are tracked in ``spread_cost_inflight`` so
    repeated polls don't enqueue duplicate batches for the same markets while a
    refresh is pending.
    """
    api_queue = getattr(app_state, "api_queue", None)
    if api_queue is None:
        return
    inflight: set[str] = getattr(app_state, "spread_cost_inflight", set())
    app_state.spread_cost_inflight = inflight
    todo = [e for e in stale if e not in inflight]
    if not todo:
        return
    inflight.update(todo)
    asyncio.create_task(_refresh_spread_cost(app_state, api_queue, todo))


async def _refresh_spread_cost(app_state, api_queue, epics: list[str]) -> None:
    """Fetch market details for ``epics`` and update the spread-cost cache."""
    cache: dict[str, tuple[datetime, float, float, float | None]] = (
        app_state.spread_cost_cache
    )
    inflight: set[str] = app_state.spread_cost_inflight
    try:
        for start in range(0, len(epics), _MARKET_BATCH_SIZE):
            batch = epics[start : start + _MARKET_BATCH_SIZE]
            try:
                data = await api_queue.get(
                    f"/markets?epics={','.join(batch)}",
                    version=1,
                    suppress_error_logging=True,
                    priority=Priority.NORMAL,
                    label="dashboard: spread cost",
                )
            except Exception as exc:
                logger.debug("Background spread-cost refresh failed: %s", exc)
                continue
            now = datetime.now(UTC)
            for detail in data.get("marketDetails", []):
                instrument = detail.get("instrument", {})
                epic = instrument.get("epic")
                if not epic:
                    continue
                snapshot = detail.get("snapshot", {})
                bid = _to_float_or_none(snapshot.get("bid"))
                offer = _to_float_or_none(snapshot.get("offer"))
                if bid is None or offer is None:
                    continue
                rules = detail.get("dealingRules", {})
                min_size = float(rules.get("minDealSize", {}).get("value", 1) or 1)
                currency = (instrument.get("currencies") or [{}])[0].get("code", "EUR")
                epp = euro_per_point(detail, min_size, currency)
                points = offer - bid
                cache[epic] = (
                    now,
                    points * epp,
                    points,
                    euro_per_point_for_one_buy(detail),
                )
    finally:
        inflight.difference_update(epics)


def _kpi_freshness(last_refresh: datetime | None) -> tuple[str, str]:
    """Return (color, short label) describing how fresh a refresh timestamp is.

    Green when refreshed today, amber when stale (earlier day), red when never.
    """
    if last_refresh is None:
        return "#ef4444", "Not refreshed"
    local_refresh = last_refresh.astimezone(_PARIS)
    if local_refresh.date() == date.today():
        return "#4ade80", f"Today {local_refresh.strftime('%H:%M')}"
    return "#f59e0b", local_refresh.strftime("%d/%m %H:%M")


def _open_reason_label(reason: str | None) -> tuple[str, str]:
    """Map a stored ``reason_open`` value to a (label, color) for display."""
    mapping = {
        "manual": ("Manual", "#60a5fa"),
        "auto": ("Script / Job", "#a78bfa"),
        # Opened by the recovery-revert rule (ALLOW_RECOVERY_REVERT): the
        # previous trade on this epic was stopped out at a loss on its opening
        # stop and this position took the opposite side.
        "recovery_revert": ("Revert (stop-out)", "#f59e0b"),
    }
    if reason in mapping:
        return mapping[reason]
    if reason:
        return reason.replace("_", " ").title(), "#94a3b8"
    return "—", "#64748b"


#: How each regime reads in the market table: label, colour, and the one-line
#: explanation behind the tooltip. Mirrors the reading panel's tones so the same
#: market says the same thing in both views.
_REGIME_DISPLAY = {
    "TREND_UP": ("Trend ↑", "#4ade80", "directional path, pointing up"),
    "TREND_DOWN": ("Trend ↓", "#ef4444", "directional path, pointing down"),
    "RANGE": ("Range", "#f59e0b", "choppy and contained — mean-reverting"),
    "VOLATILE": ("Volatile", "#ef4444", "choppy and agitated — swings going nowhere"),
    "UNKNOWN": ("—", "#64748b", "not enough history to judge"),
}

#: How each move phase reads: a three-segment gauge (filled left to right), a
#: label, a colour, and what earned it. See
#: :class:`~src.core.reading.MovePhase` — it is the age of the momentum leg, not a
#: forecast.
_PHASE_DISPLAY = {
    "START": (
        "▪▫▫",
        "Start",
        "#4ade80",
        "young leg — the 9/21 momentum crossing carrying it is recent",
    ),
    "MIDDLE": (
        "▪▪▫",
        "Mid",
        "#f59e0b",
        "established leg — the crossing has held and the price still holds "
        "most of the range it travelled",
    ),
    "END": (
        "▪▪▪",
        "End",
        "#ef4444",
        "finishing leg — more than half the range it travelled has been given back",
    ),
    "NONE": (
        "▫▫▫",
        "—",
        "#64748b",
        "no move to be inside of — the momentum averages sit inside the "
        "market's own candle noise",
    ),
}

#: Arrow stating which way the momentum leg points, appended to its phase.
_MOVE_ARROW = {"UP": " ↑", "DOWN": " ↓", "FLAT": ""}


def _regime_label(regime: str | None) -> tuple[str, str, str]:
    """Map a stored regime value to ``(label, colour, tooltip)`` for the table."""
    return _REGIME_DISPLAY.get(regime or "UNKNOWN", _REGIME_DISPLAY["UNKNOWN"])


def _phase_label(
    phase: str | None, direction: str | None = None
) -> tuple[str, str, str, str]:
    """Map a move phase to ``(gauge, label, colour, tooltip)`` for the table.

    ``direction`` is the leg's own direction (:attr:`CurveReading.move_direction`):
    "Start" alone does not say start of *what*, so its arrow rides with the label.
    """
    gauge, label, color, why = _PHASE_DISPLAY.get(
        phase or "NONE", _PHASE_DISPLAY["NONE"]
    )
    arrow = _MOVE_ARROW.get(direction or "FLAT", "")
    return gauge, f"{label}{arrow}", color, why


#: Sort rank of the move phases, so clicking the Momentum column orders the
#: table by how far along each move is rather than alphabetically.
_PHASE_RANK = {"NONE": 0, "START": 1, "MIDDLE": 2, "END": 3}


def _close_reason_label(reason: str | None) -> tuple[str, str]:
    """Map a stored ``reason_close`` value to a (label, color) for display."""
    mapping = {
        "win": ("Target hit", "#4ade80"),
        "loose": ("Stop loss", "#ef4444"),
        "follower": ("Trailing stop", "#f59e0b"),
        "zero": ("Break-even", "#94a3b8"),
        "now": ("Forced close", "#f59e0b"),
        "end_of_day": ("End of day", "#60a5fa"),
        "manual": ("Manual", "#60a5fa"),
        # Queued from the chart: "close as soon as the P&L clears X €".
        "euro_target": ("Euro target", "#60a5fa"),
        "closed_externally": ("IG / external", "#a78bfa"),
        "not_found_in_ig": ("Not found (IG)", "#94a3b8"),
        "never_opened": ("Never opened", "#64748b"),
        # Decided by the ``adaptive`` zone updater from the reading of the market
        # since the open (see src/exit/zones/adaptive.py): the position was closed
        # because the move it was opened for stopped happening, not because a
        # price level was reached.
        "reversal": ("Reversal read", "#f97316"),
        "flat_cut": ("Flat — cut", "#ef4444"),
        "flat_breakeven": ("Flat — no loss", "#94a3b8"),
        "flat_profit": ("Flat — gain taken", "#4ade80"),
        # The 10:00 basket closed as a whole (src/exit/zones/basket.py).
        "basket_win": ("Basket — gain taken", "#4ade80"),
        # ``basketlock`` (src/exit/zones/basketlock.py): a winner banked when the
        # book locked, and a locked loser closed once back in profit.
        "basket_bank": ("Basket — winner banked", "#4ade80"),
        "basket_recover": ("Basket — loser recovered", "#4ade80"),
        # ``basketguard`` (src/exit/zones/basketguard.py): an only-losing leg
        # closed at 13:00 because its market's five-day trend went against it.
        "basket_guard": ("Basket — cut against trend", "#ef4444"),
        "basket_eod": ("Basket — 17:30 close", "#60a5fa"),
        # ``daytrail`` (src/exit/zones/daytrail.py): closed by the clock at the
        # day's end, whatever the result.
        "day_end": ("Day end — 20:00 UTC", "#60a5fa"),
    }
    if reason in mapping:
        return mapping[reason]
    if reason:
        return reason.replace("_", " ").title(), "#94a3b8"
    return "—", "#64748b"


# ``reason_close`` values that mean the exit was imposed from outside the close
# plan (a clock, a human, or IG itself) rather than decided by a price level.
_FORCED_CLOSE_REASONS = {
    "end_of_day",
    "basket_eod",
    "day_end",
    "manual",
    "euro_target",
    "now",
    "closed_externally",
    "not_found_in_ig",
}

# A stop-out reached within this window of the open is read as "the stop was
# sitting inside the market's own noise", not as a genuine adverse move.
_QUICK_STOP_SECONDS = 180
# Initial stop closer than this many spreads from the entry: same conclusion.
_TIGHT_STOP_SPREADS = 2.0
# A loss no bigger than this multiple of the spread cost never really moved
# against us — it is the round trip itself that was paid.
_SPREAD_LOSS_MULT = 1.2


def _initial_stop_level(position: Position) -> float | None:
    """Protective stop level the position was opened with, or ``None``.

    ``level_stop`` is ratcheted in place, so the *initial* level is read from the
    first ``stop_history`` point (seeded at open) when one exists and only falls
    back to the current column for legacy rows without a history.
    """
    history = getattr(position, "stop_history", None)
    if history:
        first = history[0]
        if isinstance(first, dict):
            level = first.get("broker") or first.get("level")
            if level:
                return float(level)
    if position.level_stop:
        return float(position.level_stop)
    return None


def _held_seconds(position: Position) -> float | None:
    """How long the position stayed open, in seconds (``None`` when unknown)."""
    if position.time_open is None or position.time_close is None:
        return None
    day = position.date or date.today()
    opened = datetime.combine(day, position.time_open, tzinfo=UTC)
    closed = datetime.combine(day, position.time_close, tzinfo=UTC)
    return (closed - opened).total_seconds()


def _loss_explanation(position: Position, pnl: float) -> str:
    """One-sentence, human-readable diagnosis of *why* a trade lost money.

    Five archetypes, tested in order of how strongly the stored data supports
    them (an imposed exit tells us more than a price pattern, a ratcheted stop
    more than a bare stop-out). Returns an empty string for a winning trade —
    a gain needs no excuse.
    """
    if pnl >= 0:
        return ""

    if position.reason_close in _FORCED_CLOSE_REASONS:
        return (
            "Forced exit — the position was closed by the clock, by hand or by IG "
            "itself, before the close plan had reached any of its levels."
        )

    spread = float(position.pip_spread) if position.pip_spread else None
    epp = (
        float(position.euro_per_point)
        if getattr(position, "euro_per_point", None)
        else None
    )
    spread_cost = spread * epp if (spread and epp) else None
    if spread_cost and abs(pnl) <= spread_cost * _SPREAD_LOSS_MULT:
        return (
            "Spread never earned back — price ended where it started and the loss "
            "is essentially the cost of crossing the spread once."
        )

    history = getattr(position, "stop_history", None)
    if history and len(history) > 1:
        return (
            "Gain given back — the trade moved into profit and ratcheted its stop "
            "up, then reversed and was stopped out below break-even."
        )

    held = _held_seconds(position)
    entry = float(position.level_open) if position.level_open else None
    stop = _initial_stop_level(position)
    stop_distance = (
        abs(entry - stop) if (entry is not None and stop is not None) else None
    )
    too_tight = (held is not None and held <= _QUICK_STOP_SECONDS) or (
        stop_distance is not None
        and spread is not None
        and stop_distance <= spread * _TIGHT_STOP_SPREADS
    )
    if too_tight:
        return (
            "Stop too tight — the protective stop sat inside the instrument's own "
            "noise and was taken out almost immediately after the entry."
        )

    return (
        "Market reversed after the open — the move turned against the position "
        "right after the entry and never came back to break-even."
    )


def _epic_day_pnls(positions: list[Position]) -> dict[str, float]:
    """Net today's closed positions per epic: ``{epic: realized euro P&L}``.

    An epic traded twice in the day is netted into a single figure — the "Avg /
    epic" tile measures instruments, not trades, so the two sides of a round trip
    on the same market must not count as two independent results. The modal
    behind the tile still lists every open/close cycle individually.
    """
    totals: dict[str, float] = {}
    for p in positions:
        totals[p.epic] = totals.get(p.epic, 0.0) + _display_pnl(p)
    return totals


def _display_pnl(position: Position) -> float:
    """Return the P&L to display for a closed position.

    Mirrors the KPI computation: use the stored ``euro`` when it is non-zero,
    otherwise recompute from open/close levels (fallback for pre-fix positions).
    """
    stored = float(position.euro) if position.euro is not None else None
    if stored is not None and abs(stored) >= 0.001:
        return stored
    if position.level_open and position.level_close:
        move = float(position.level_close) - float(position.level_open)
        # A short gains when the price falls — mirror the move (same sign rule as
        # TradingService._euro_pnl), else win/loss and the P&L read inverted.
        if position.direction == "SELL":
            move = -move
        if position.euro_per_point is not None and float(position.euro_per_point) != 0:
            return move * float(position.euro_per_point)
        return move * (position.quantity or 1)
    return stored or 0.0


def _selection_names(settings) -> dict[str, str]:
    """Return the active entry / stop / close names for the title-bar chips."""
    return {
        "open_strategy": settings.open_strategy,
        "stop_strategy": settings.stop_strategy,
        "close_zones": (
            f"{settings.close_zonestart}/{settings.close_zonemarge}/"
            f"{settings.close_zonesecure}/{settings.close_zoneprofit}"
        ),
    }


async def _gather_dashboard_state(request: Request) -> dict:
    """Collect every piece of live state the dashboard renders.

    Shared by the full-page route (:func:`dashboard`) and the live polling
    endpoint (:func:`api_dashboard_fragments`) so both always render from an
    identical snapshot.
    """
    buffer = request.app.state.buffer
    session_factory = request.app.state.session_factory
    scheduler = request.app.state.scheduler
    epics = buffer.tracked_epics

    # Epic list KPI — from scheduler in-memory list
    all_epics = scheduler.all_epics if scheduler else []
    epic_last_refresh: datetime | None = (
        scheduler.epic_last_refresh if scheduler else None
    )
    today = date.today()
    epic_kpi_color, refresh_label = _kpi_freshness(epic_last_refresh)

    # Tradable epic list KPI — open/TRADEABLE subset, refreshed hourly
    tradable_epics = scheduler.tradable_epics if scheduler else []
    tradable_last_refresh: datetime | None = (
        scheduler.tradable_last_refresh if scheduler else None
    )
    tradable_kpi_color, tradable_refresh_label = _kpi_freshness(tradable_last_refresh)

    # Build market data summary — only the day's live list (the ~40 epics fed
    # right now, today's traded ones included). The buffer keeps the history of
    # markets that dropped out of it; those are no longer followed, so they are
    # not shown here. Without a scheduler, every buffered epic is shown.
    if scheduler:
        buffered = set(epics)
        market_epics = [e for e in scheduler.live_epics if e in buffered]
    else:
        market_epics = epics
    market_summary = []
    for epic in market_epics:
        buf = buffer.get(epic)
        if buf and buf.last:
            # Shape of the market, read from the buffer alone (no IG call, never
            # the API queue): the regime and how far along its current
            # directional move the price is. The raw high/low pair this replaced
            # in the table said nothing the "Bid % range" column does not
            # already show; both are still kept here because that column is
            # computed from them.
            reading = CurveReading.of(buf)
            market_summary.append(
                {
                    "epic": epic,
                    "bid": buf.last.bid_close,
                    "dots": len(buf),
                    "high": max(buf.bid_closes) if buf.bid_closes else 0,
                    "low": min(buf.bid_closes) if buf.bid_closes else 0,
                    "regime": reading.regime.value,
                    "phase": reading.move_phase.value,
                    "phase_direction": reading.move_direction.value,
                }
            )

    # Euro cost of crossing the spread once at minimum deal size on each tracked
    # epic. Built from the live dealing spread and contract details, neither of
    # which is in the price buffer — read from cache (refreshed in the background,
    # never awaited here so the poll can't stall on the IG queue).
    spread_cost = _spread_cost_map(request, market_epics)
    for entry in market_summary:
        entry["spread_cost"] = spread_cost.get(entry["epic"])

    # Fetch database statistics
    kpis: dict = {}
    open_positions: list[Position] = []
    closed_positions: list[Position] = []
    day_records: list[Day] = []
    epic_db_map: dict[str, Epic] = {}
    if session_factory:
        async with session_factory() as session:
            # Available epics for trading (tracked ones)
            kpis["available_epics"] = len(epics)

            # Epic list (for the Epic List modal): enrich the in-memory names
            # from the scheduler with their persisted DB rows where available.
            if all_epics:
                epic_rows = await session.scalars(
                    select(Epic).where(Epic.name.in_(all_epics))
                )
                epic_db_map = {e.name: e for e in epic_rows}

            # Open positions — ALL of them, regardless of date. A position that
            # stays open past midnight (or one adopted from IG) keeps tying up
            # margin, so it must remain visible; scoping this to ``today`` is what
            # let live positions vanish from the dashboard while "in use" stayed
            # non-zero. Closed positions below stay scoped to today.
            open_pos = await session.scalars(
                select(Position).where(Position.state == PositionState.OPEN)
            )
            open_positions = list(open_pos)

            closed_pos = await session.scalars(
                select(Position)
                .where(Position.date == today, Position.state == PositionState.CLOSE)
                .order_by(Position.time_close.desc())
            )
            # Drop "never_opened" phantoms: provisional rows whose order never
            # confirmed at IG (deal_id never bound). They are not real trades, so
            # they must not appear in the closed table nor count toward the day's
            # P&L / wins / losses / trade count. Filtered in Python so a NULL
            # reason_close (legacy rows) is kept (SQL ``!=`` would drop NULLs).
            closed_positions = [
                p for p in closed_pos if p.reason_close != "never_opened"
            ]

            kpis["open_trades"] = len(open_positions)
            # Aggregate open P&L from the stored ``euro`` — IG's last recorded
            # unrealized figure, refreshed by the sync_positions job (~every 20s).
            # This is deliberately the SAME source the per-epic table row uses
            # (``Position.euro``), so the "OPEN" tile and the open-positions table
            # can never disagree. We do NOT recompute from the live streaming bid
            # here: that estimate (move * euro_per_point) drifted away from IG's
            # figure between syncs and made the tile and the table show different
            # P&L for the same epic. The trade-off — the figure lags the market by
            # up to one sync interval — is surfaced via the "as of" timestamp below.
            kpis["open_pnl"] = sum(
                float(p.euro) for p in open_positions if p.euro is not None
            )

            kpis["closed_trades"] = len(closed_positions)
            # Compute display PnL: use stored euro when non-zero,
            # else recompute from price levels (fallback for pre-fix positions)
            display_pnl = 0.0
            wins = 0
            losses = 0
            for p in closed_positions:
                stored = float(p.euro) if p.euro is not None else None
                if stored is not None and abs(stored) >= 0.001:
                    pnl_val = stored
                elif p.level_open and p.level_close:
                    move = float(p.level_close) - float(p.level_open)
                    # Mirror for a short (gains when price falls), else the KPI
                    # win/loss counters and the daily P&L tile invert its sign.
                    if p.direction == "SELL":
                        move = -move
                    if p.euro_per_point is not None and float(p.euro_per_point) != 0:
                        pnl_val = move * float(p.euro_per_point)
                    else:
                        pnl_val = move * (p.quantity or 1)
                else:
                    pnl_val = stored or 0.0
                display_pnl += pnl_val
                if pnl_val > 0:
                    wins += 1
                elif pnl_val < 0:
                    losses += 1
            kpis["daily_pnl"] = display_pnl
            # Today's win/loss split (shown in the Closed Positions modal).
            kpis["wins"] = wins
            kpis["losses"] = losses
            kpis["win_rate_today"] = (
                wins / len(closed_positions) if closed_positions else 0.0
            )

            # Per-epic result for the CURRENT day: what one closed instrument
            # earned or cost on average. A raw win rate says nothing about size —
            # nine 1 € wins and one 40 € loss score 90 % and still lose the day —
            # so the tile carries the average euro result per closed epic instead
            # (an epic traded twice in the day counts once, netted), and the modal
            # lists every open/close cycle behind it, worst first.
            epic_pnls = list(_epic_day_pnls(closed_positions).values())
            epic_wins = [v for v in epic_pnls if v > 0]
            epic_losses = [v for v in epic_pnls if v < 0]
            kpis["closed_epics"] = len(epic_pnls)
            kpis["avg_pnl_per_epic"] = (
                sum(epic_pnls) / len(epic_pnls) if epic_pnls else 0.0
            )
            kpis["winning_epics"] = len(epic_wins)
            kpis["losing_epics"] = len(epic_losses)
            kpis["avg_epic_win"] = sum(epic_wins) / len(epic_wins) if epic_wins else 0.0
            kpis["avg_epic_loss"] = (
                sum(epic_losses) / len(epic_losses) if epic_losses else 0.0
            )

            # Day history (last 30 days)
            thirty_ago = today - timedelta(days=30)
            day_res = await session.scalars(
                select(Day).where(Day.date >= thirty_ago).order_by(Day.date.desc())
            )
            day_records = list(day_res)
    else:
        kpis = {
            "available_epics": len(epics),
            "open_trades": 0,
            "open_pnl": 0.0,
            "closed_trades": 0,
            "daily_pnl": 0.0,
            "wins": 0,
            "losses": 0,
            "win_rate_today": 0.0,
            "closed_epics": 0,
            "avg_pnl_per_epic": 0.0,
            "winning_epics": 0,
            "losing_epics": 0,
            "avg_epic_win": 0.0,
            "avg_epic_loss": 0.0,
        }

    # "As of" time of the open P&L figures — the last successful IG position
    # sync. The OPEN tile shows IG's last recorded value (not a live estimate),
    # so it carries the time that value was relevé to make the lag explicit.
    positions_synced_at: datetime | None = (
        scheduler.positions_synced_at if scheduler else None
    )
    if positions_synced_at is not None:
        kpis["open_pnl_as_of"] = positions_synced_at.astimezone(_PARIS).strftime(
            "%H:%M:%S"
        )
    else:
        kpis["open_pnl_as_of"] = None

    # What the whole book would bank if every open position were closed at the
    # stop the group pre-pass plans for it — always more pessimistic than the live
    # unrealized total above (each candidate stop sits one noise cushion the wrong
    # side of its price). None when no group-aware close profile is selected or
    # the last pass could not value the book.
    group_book = getattr(scheduler, "group_book", None) if scheduler else None
    kpis["group_book_euro"] = group_book.total_euro if group_book else None
    # The basket's book target (``basket`` / ``basketlock``), editable from the
    # OPEN tile; None when the close has no euro target or nothing was valued.
    basket_target = bool(group_book and getattr(group_book, "basket_target", False))
    kpis["basket_target_euro"] = group_book.gate_euro if basket_target else None
    kpis["basket_target_manual"] = bool(
        basket_target and getattr(group_book, "target_manual", False)
    )

    kpis["all_epics_count"] = len(all_epics)
    kpis["epic_kpi_color"] = epic_kpi_color
    kpis["refresh_label"] = refresh_label
    kpis["tradable_count"] = len(tradable_epics)
    kpis["tradable_kpi_color"] = tradable_kpi_color
    kpis["tradable_refresh_label"] = tradable_refresh_label

    # Wallet KPI — cash available to open vs. margin tied up by open positions.
    # Cached read; a stale value triggers a background refresh (never awaited).
    balance = _fetch_account_balance(request)
    if balance:
        kpis["wallet_available"] = _to_float_or_none(balance.get("available"))
        kpis["wallet_used"] = _to_float_or_none(balance.get("deposit"))
    else:
        kpis["wallet_available"] = None
        kpis["wallet_used"] = None

    # API Guard & Error log
    guard = request.app.state.guard
    error_log = request.app.state.error_log
    guard_stats = guard.stats() if guard else None
    error_entries = error_log.get_all() if error_log else []

    # API queue
    api_queue = getattr(request.app.state, "api_queue", None)
    queue_stats = api_queue.stats() if api_queue else None
    queue_recent = api_queue.recent() if api_queue else []
    queue_pending_tasks = api_queue.pending_tasks() if api_queue else []
    queue_errors = api_queue.errors() if api_queue else []

    # Server log buffer
    log_buffer = getattr(request.app.state, "log_buffer", None)
    log_entries = log_buffer.get_all() if log_buffer else []

    # Human-readable instrument name (IG description), mirrored from the Epic
    # List. Sourced from the DB epic rows keyed by epic identifier; a dash when
    # the epic has not been enriched (discovered) yet.
    # Markets already traded today and since closed: the watched list keeps them
    # subscribed for the rest of the day (see src/markets/risk_tiers.py) so the
    # curve AFTER the exit stays recorded. Flag the row with what the epic banked
    # so the table says why a market nothing is riding is still live.
    banked_by_epic: dict[str, float] = {}
    for p in closed_positions:
        banked_by_epic[p.epic] = banked_by_epic.get(p.epic, 0.0) + float(p.euro or 0)
    open_epics_now = {p.epic for p in open_positions}

    # Next close of the market behind every open position — the last moment the
    # position can still be closed or its stop lifted today.
    market_close = {
        epic: _market_close_view(scheduler, buffer, epic) for epic in open_epics_now
    }

    for entry in market_summary:
        epic_row = epic_db_map.get(entry["epic"])
        entry["name"] = (epic_row.description or "—") if epic_row else "—"
        entry["market_close"] = market_close.get(entry["epic"])
        entry["followed"] = (
            entry["epic"] in banked_by_epic and entry["epic"] not in open_epics_now
        )
        entry["followed_pnl"] = banked_by_epic.get(entry["epic"])

    return {
        "market_summary": market_summary,
        "kpis": kpis,
        "all_epics": all_epics,
        "epic_db_map": epic_db_map,
        "guard_stats": guard_stats,
        "error_entries": error_entries,
        "queue_stats": queue_stats,
        "queue_recent": queue_recent,
        "queue_pending_tasks": queue_pending_tasks,
        "queue_errors": queue_errors,
        "open_positions": open_positions,
        # epic -> next-close view (None when unknown), open positions only.
        "market_close": market_close,
        "closed_positions": closed_positions,
        "day_records": day_records,
        "bot_paused": scheduler.is_paused if scheduler else None,
        # Auto-open switch: True when the bot may open by itself. Defaults to
        # True with no scheduler so the banner never claims a block that is not
        # actually in force (the web app runs even in degraded mode).
        "auto_open_enabled": scheduler.auto_open_enabled if scheduler else True,
        # Active open / stop / close selection, read straight from .env (the
        # single source of truth). Part of the state — and not of the static
        # shell — because the title bar carrying these chips is now the
        # auto-open switch itself, re-rendered on every poll.
        "selection": _selection_names(request.app.state.settings),
        # Automatic-open mode read from .env: "auto" places the orders,
        # "notify" hands every validated intent to the user as a signal.
        "open_mode": getattr(request.app.state.settings, "open_mode", "auto"),
        # Proposed opens still waiting for a decision (empty in "auto" mode).
        "signals": scheduler.signals.as_dicts() if scheduler else [],
        "scheduler_available": scheduler is not None,
        "jobs": scheduler.jobs_status() if scheduler else [],
        "log_entries": log_entries,
        # IG connection state for the degraded-mode banner: the web server runs
        # even when login fails, so the dashboard explains the situation rather
        # than crashing. Set by run_bot's connection loop on app.state.
        "startup_error": getattr(request.app.state, "startup_error", None),
        "connecting": getattr(request.app.state, "connecting", False),
    }


# Tooltip of a market neither IG's published hours nor the candles say anything of.
MARKET_CLOSE_UNKNOWN = (
    "No trading hours known for this market: it is not in the published-hours "
    "file (config/market_hours.json) and its candle history shows no recurring "
    "close."
)
# Minutes before the close at which the countdown turns amber, then red.
_CLOSE_SOON_MINUTES = 60
_CLOSE_IMMINENT_MINUTES = 15
# A market that reopens within this many minutes only pauses; a close further
# than a day away means the market trades through the night.
_PAUSE_MAX_MINUTES = 240
_ALL_NIGHT_MINUTES = 24 * 60
_TONE_QUIET = "#94a3b8"
_TONE_SOON = "#f59e0b"
_TONE_ALERT = "#ef4444"


def _fmt_countdown(minutes: int) -> str:
    """Format a number of minutes as ``12 min`` or ``1h05``."""
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60}h{minutes % 60:02d}"


def _countdown_tone(minutes: int) -> str:
    """Grey, then amber within the hour, then red within the last 15 minutes."""
    if minutes <= _CLOSE_IMMINENT_MINUTES:
        return _TONE_ALERT
    if minutes <= _CLOSE_SOON_MINUTES:
        return _TONE_SOON
    return _TONE_QUIET


def _paris_clock(moment: datetime, now: datetime) -> str:
    """``HH:MM`` on the Paris clock, prefixed by the weekday when not today."""
    local = moment.astimezone(_PARIS)
    day = "" if local.date() == now.astimezone(_PARIS).date() else "%a "
    return local.strftime(f"{day}%H:%M")


def _learned_closes_text(hours: SessionHours | None, epic: str, now: datetime) -> str:
    """The closes learned from candles, as Paris ``HH:MM`` (empty when none)."""
    if hours is None:
        return ""
    return ", ".join(
        close.on(now).astimezone(_PARIS).strftime("%H:%M")
        + (" (pause)" if close.is_pause else "")
        for close in hours.closes(epic)
    )


def _published_close_view(
    schedule: MarketSchedule, as_of: date | None, observed: str, now: datetime
) -> dict:
    """The market-close view of a market whose hours IG publishes."""
    status = schedule.status(now)
    title = (
        f"IG published hours (Paris time, as printed on {as_of}): "
        f"{schedule.label}. Holidays and early closes are not included."
    )
    if observed:
        title += f" Candles of this market stop at {observed}."
    view = {
        "source": "published",
        "closed": not status.is_open,
        "minutes": None,
        "pause": False,
        "at": status.closes_at.isoformat() if status.closes_at else None,
        "title": title,
    }
    if not status.is_open:
        opens = (
            f" · opens {_paris_clock(status.opens_at, now)}" if status.opens_at else ""
        )
        return {**view, "lead": "Market", "text": f"closed{opens}", "tone": _TONE_ALERT}
    if status.closes_at is None:
        return {
            **view,
            "lead": "Open",
            "text": "24h · never closes",
            "tone": _TONE_QUIET,
        }
    minutes = max(0, int((status.closes_at - now).total_seconds() // 60))
    closes = _paris_clock(status.closes_at, now)
    if minutes > _ALL_NIGHT_MINUTES:
        # No close tonight: the position can be managed through the night.
        return {
            **view,
            "minutes": minutes,
            "lead": "Open",
            "text": f"24h · closes {closes}",
            "tone": _TONE_QUIET,
        }
    pause_minutes = status.pause_minutes
    is_pause = pause_minutes is not None and pause_minutes <= _PAUSE_MAX_MINUTES
    pause = (
        f" (pause → {status.opens_at.astimezone(_PARIS).strftime('%H:%M')})"
        if is_pause and status.opens_at is not None
        else ""
    )
    return {
        **view,
        "minutes": minutes,
        "pause": is_pause,
        "lead": "Closes",
        "text": f"{closes}{pause} · in {_fmt_countdown(minutes)}",
        "tone": _countdown_tone(minutes),
    }


def _learned_close_view(
    hours: SessionHours, buffer, epic: str, now: datetime
) -> dict | None:
    """The market-close view of a market known only by its candle history."""
    buf = buffer.get(epic) if buffer is not None else None
    last = buf.last if buf else None
    status = hours.status(
        epic, now=now, last_quote=last.timestamp if last is not None else None
    )
    if status is None:
        return None
    title = (
        f"Market closes (Paris time): {_learned_closes_text(hours, epic, now)}. "
        f"Learned from {status.session.days_seen} days of this market's candles — "
        "IG publishes no hours for it, so treat it as a habit, not a guarantee."
    )
    view = {
        "source": "learned",
        "at": status.next_close.isoformat(),
        "title": title,
    }
    if status.closed_since is not None:
        return {
            **view,
            "closed": True,
            "minutes": None,
            "pause": False,
            "lead": "Market",
            "text": f"closed since {_paris_clock(status.closed_since, now)}",
            "tone": _TONE_ALERT,
        }
    minutes = max(0, int((status.next_close - now).total_seconds() // 60))
    pause = " (pause)" if status.session.is_pause else ""
    return {
        **view,
        "closed": False,
        "minutes": minutes,
        "pause": status.session.is_pause,
        "lead": "Closes",
        "text": (
            f"{_paris_clock(status.next_close, now)}{pause}"
            f" · in {_fmt_countdown(minutes)}"
        ),
        "tone": _countdown_tone(minutes),
    }


def _market_close_view(
    scheduler, buffer, epic: str, now: datetime | None = None
) -> dict | None:
    """What the dashboard says about the next close of ``epic``'s market.

    Answers "until when can I still close or lift my stop". Two sources, in
    order:

    1. the trading hours **IG publishes** (:mod:`src.markets.market_hours`) —
       exact sessions, so the view also knows a market is closed right now and
       when it reopens;
    2. failing that, the closes **learned** from the candle history
       (:mod:`src.markets.session_hours`), for the markets IG's pages do not
       list.

    Read from memory only (the two tables and the price buffer): no IG call,
    never the API queue. Times are on the Paris wall clock, like every other
    time on the dashboard.

    Returns None when neither source knows the epic. Otherwise a dict with the
    ready-to-print ``text``, the word that introduces it on the chart badge
    (``lead``), its ``tone`` colour, a ``title`` naming the source, and the raw
    ``source`` / ``closed`` / ``minutes`` / ``pause`` / ``at`` (ISO UTC) facts.
    """
    if not scheduler:
        return None
    now = now or datetime.now(UTC)
    learned = getattr(scheduler, "session_hours", None)
    if not isinstance(learned, SessionHours):
        learned = None
    published = getattr(scheduler, "market_hours", None)
    if isinstance(published, MarketHours):
        schedule = published.schedule(epic)
        if schedule is not None:
            return _published_close_view(
                schedule,
                published.as_of,
                _learned_closes_text(learned, epic, now),
                now,
            )
    if learned is None:
        return None
    return _learned_close_view(learned, buffer, epic, now)


def _bid_pct(bid: float, low: float, high: float) -> float:
    """Return bid position as % within known [low, high] range."""
    if high == low:
        return 50.0
    return max(0.0, min(100.0, (bid - low) / (high - low) * 100))


def _pnl_color(value: float) -> str:
    """Green for a non-negative P&L, red otherwise (dashboard convention)."""
    return "#4ade80" if value >= 0 else "#ef4444"


def _unrealized_pnl_color(value: float) -> str:
    """Colour for a P&L that is only *potential* (open positions).

    Deliberately muted next to the realized convention above — dark green instead
    of green, orange instead of red — so a glance at the KPI bar tells banked
    money apart from money the market has not paid yet.
    """
    return "#15803d" if value >= 0 else "#f97316"
