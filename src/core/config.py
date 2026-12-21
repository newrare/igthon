"""Application configuration loaded from environment variables."""

from enum import StrEnum
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# config.py lives at src/core/config.py, so the project root (where .env sits)
# is three parents up. Resolve first so it works regardless of the CWD.
_ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"


class IGEnvironment(StrEnum):
    """IG API environment selector."""

    DEMO = "demo"
    LIVE = "live"


class Settings(BaseSettings):
    """Application settings loaded from .env file."""

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        # Validation errors must never echo .env values (API keys, passwords).
        hide_input_in_errors=True,
    )

    # IG API — each account has its own full credential set in .env
    # (IG_DEMO_* / IG_LIVE_*: API key, username, password, account id) and
    # IG_ENV alone picks which set the bot logs in with. The resolved
    # ig_api_key / ig_username / ig_password / ig_account_id are filled from the
    # selected set by ``_select_ig_credentials`` (passing them directly, as the
    # tests do, bypasses the selection).
    ig_env: IGEnvironment = IGEnvironment.DEMO
    ig_demo_api_key: str = ""
    ig_demo_username: str = ""
    ig_demo_password: str = ""
    ig_demo_account_id: str = ""
    ig_live_api_key: str = ""
    ig_live_username: str = ""
    ig_live_password: str = ""
    ig_live_account_id: str = ""
    ig_api_key: str = ""
    ig_username: str = ""
    ig_password: str = ""
    ig_account_id: str = ""

    # Database
    database_url: str = "sqlite:///./ig_trading.db"

    # Web
    web_host: str = "0.0.0.0"
    web_port: int = 8000

    # Market scanner — search-term based discovery.
    # Each term is passed to GET /markets?searchTerm=X (v1). Broad terms are used
    # deliberately: a currency code like "USD" returns every pair containing it,
    # so a handful of codes cover all FX majors/minors/crosses. Off-class results
    # (SHARES/RATES/…) that broad terms also return are dropped by the
    # instrument-type filter (``scanner_allowed_instrument_types``), so widening
    # the terms improves coverage without polluting the universe.
    # Override via SCANNER_SEARCH_TERMS='["USD","Gold",...]' in .env
    scanner_search_terms: list[str] = [
        # Forex — broad currency-code searches (each returns all pairs with it).
        "USD",
        "EUR",
        "GBP",
        "JPY",
        "AUD",
        "CAD",
        "CHF",
        "NZD",
        # Indices — broad term plus regional names not always surfaced by "Index".
        "Index",
        "Germany 40",
        "UK 100",
        "Wall Street",
        "US Tech 100",
        "US 500",
        "France 40",
        "Japan 225",
        "Australia 200",
        "EU Stocks 50",
        "Netherlands 25",
        "Spain 35",
        "Hong Kong",
        # Commodities — broad terms plus named contracts.
        "Oil",
        "Gold",
        "Silver",
        "Brent Crude",
        "Natural Gas",
        "Copper",
        "Wheat",
        "Sugar",
        "Coffee",
        "Cocoa",
        "Corn",
        "Platinum",
    ]

    # Asset classes to keep in the tradable universe. IG search returns
    # instruments of every kind (including SHARES whose name matches a commodity
    # or index term — e.g. gold miners for "Gold", with epics ending in
    # ``.CASH``). Only these ``instrumentType`` values are retained, applied both
    # at search time and on the fetched market details; everything else (SHARES,
    # RATES, SECTORS, BINARY, …) is dropped. Markets whose type is unknown/blank
    # are kept (we can't prove they're out of scope).
    # Override via SCANNER_ALLOWED_INSTRUMENT_TYPES='["CURRENCIES",...]' in .env
    scanner_allowed_instrument_types: list[str] = [
        "CURRENCIES",
        "INDICES",
        "COMMODITIES",
    ]

    # Candle persistence — durable price history for charts + backtesting.
    # Populated passively from the existing collect-and-analyze fetch (no extra
    # API calls). Candles older than the retention window are dumped to CSV
    # (for offline simulation) then deleted from the live table.
    candle_retention_days: int = 7
    candle_dump_dir: str = "./dumps"

    # Backtest contract table — epic → € per point, so an offline backtest can
    # report a euro P&L. The candle archive holds prices only (no contract size,
    # no quote currency), and a single global € / point would flatten every forex
    # trade to 0.00 €, so the value is captured once per epic from /markets by
    # ``python -m src.scripts.dump_euro_per_point`` and read from this file.
    # A missing file is not an error: the backtest still reports counts and
    # percentage returns, and names the epics it could not price.
    backtest_contract_file: str = "./config/euro_per_point.json"

    # Trading hours IG publishes on its help pages, transcribed per epic (the API
    # exposes none). Read by the dashboard to say when a position's market closes
    # — display only. A missing or malformed file is logged and the dashboard
    # falls back to the closes learned from the candle history.
    market_hours_file: str = "./config/market_hours.json"

    # API queue — serialises and throttles all IG API calls
    queue_max_attempts: int = 3  # 3-strike budget for transient errors
    queue_retry_margin_seconds: int = 5  # margin added on top of the guard cooldown
    queue_recent_size: int = 50  # dashboard recent-tasks ring buffer size

    # Streaming — live candles via Lightstreamer (replaces /prices polling).
    # The historical /prices endpoint is only used as a fallback to seed the
    # indicator buffer when the candle table has no recent history for an epic.
    streaming_enabled: bool = True  # master switch; False = legacy polling path
    streaming_resolution: str = "1MINUTE"  # Lightstreamer CHART scale
    streaming_max_epics: int = 40  # IG hard cap: 40 subscriptions per connection
    streaming_reconnect_max_backoff_seconds: int = 60
    # Watchdog: an open position's epic must always have a live feed. If its most
    # recent streamed candle is older than this (or it has none), the scheduler
    # force re-subscribes it — covers an individual Lightstreamer subscription that
    # silently stalls/expires without a full disconnect. Keep comfortably above
    # the candle resolution (3x a 1-minute bar) to avoid churn on slow markets.
    streaming_stale_seconds: int = 180

    # Rolling in-memory candle window kept per epic. This is a HARD CEILING on the
    # history ANY strategy can see, whatever its own lookback says: a strategy
    # declaring a longer window is silently evaluated on a truncated one (the
    # scheduler logs a warning at startup when that happens). Raise this rather
    # than shrinking a strategy parameter — the candles exist in the DB, it is the
    # buffer that cuts them. See docs/DATAFLOW.md §3.
    buffer_max_candles: int = 200  # ~3 h 20 of 1-minute candles

    # Position monitoring is driven by candle ARRIVAL, not by a fixed clock (the
    # cron job remains as a heartbeat). Candles for the ~40 streamed epics land
    # together, so the trigger is debounced: the first arrival schedules one
    # whole-book pass this many seconds later, and every other arrival in that
    # window joins it. It must stay short (the whole point is cutting latency) but
    # long enough to coalesce one wave — the group pre-pass needs every open
    # position priced in the SAME pass. See docs/DATAFLOW.md §5.
    monitor_debounce_seconds: float = 2.0

    # Open / stop / close selection — the trading decisions are decoupled and
    # chosen independently, and the ``.env`` file is the SINGLE source of truth:
    # there is no code default (empty string here), no database persistence and no
    # dashboard switching. The entry strategy (src/entry/) decides only the
    # direction; the stop policy (src/stops/) places the initial protective stop;
    # the close profile (src/exit/) owns the break-even/margin references and
    # every per-tick stop update. The rest of the pipeline (gates, orders, sizing,
    # simulator, dashboard) is shared. Registered names: src/entry/__init__.py,
    # src/stops/__init__.py and src/exit/zones/__init__.py.
    #
    # The close side is split into FOUR independent zones (the single composer
    # profile ``close_zoneprofit`` wires one updater per zone), each selected on
    # its own so its behaviour can be tuned without influencing the other three:
    #   CLOSE_ZONESTART  — follower → break-even   (ZONESTART_UPDATERS)
    #   CLOSE_ZONEMARGE  — break-even → margin     (ZONEMARGE_UPDATERS)
    #   CLOSE_ZONESECURE — margin → profit trigger (ZONESECURE_UPDATERS)
    #   CLOSE_ZONEPROFIT — above the profit trigger (ZONEPROFIT_UPDATERS)
    #
    # Each field is REQUIRED: a missing/empty or unknown value makes startup fail
    # with a clear "configure your .env" message (see
    # ``validate_strategy_selection`` in src/core/scheduler.py).
    open_strategy: str = ""  # e.g. open_ranking / open_saferanking / open_allincrease
    stop_strategy: str = ""  # e.g. stop_support / stop_atr
    close_zonestart: str = ""  # zone follower→break-even  (e.g. hold)
    close_zonemarge: str = ""  # zone break-even→margin    (e.g. limitloose)
    close_zonesecure: str = ""  # zone margin→profit        (e.g. breakeven_half)
    close_zoneprofit: str = ""  # zone above profit trigger (e.g. trailing_ratchet)
    # Paris time (HH:MM) from which ``CLOSE_ZONESTART=basketguard`` judges, leg
    # by leg, a basket that has not reached its target (see
    # src/exit/zones/basketguard.py). Read by that updater only.
    basket_guard_switch: str = "13:00"

    # Automatic-open mode (OPEN_MODE) — GLOBAL to every open strategy.
    #   auto   : an entry intent that passes the pre-open gates is opened for real.
    #   notify : the very same intent, having passed the very same gates, opens
    #            NOTHING. It is recorded as a signal (src/core/signals.py), the
    #            dashboard raises a browser notification, and the user goes and
    #            reads the market before deciding. The manual Buy/Sell buttons are
    #            unaffected: they are human opens and never pass through the mode.
    # REQUIRED like the selection names: a rule that decides whether the bot may
    # place an order on its own must be stated explicitly, never silently
    # defaulted (see ``validate_strategy_selection`` in src/core/scheduler.py).
    open_mode: str = ""

    # Same-day re-open policy — GLOBAL to every open strategy (ALLOW_SAME_DAY_REOPEN).
    # False: an epic may be opened at most ONCE per day. Whatever the direction
    # (BUY or SELL), once a position has been opened on an epic today that epic is
    # out for the rest of the day — the portfolio rotates across markets instead of
    # re-entering the same curve after a close.
    # True: an epic becomes a candidate again as soon as it holds no open position,
    # so the same market can be opened several times in one day.
    # Concurrent duplicates on a still-open epic are ALWAYS blocked by the shared
    # ``epic_already_open`` gate, independently of this flag; a manual dashboard
    # open also bypasses it (explicit human action).
    # REQUIRED like the selection names above: no code default, so ``None`` here
    # means "missing from .env" and startup fails with an actionable message
    # instead of silently picking a policy (see ``validate_strategy_selection``).
    allow_same_day_reopen: bool | None = None

    # Recovery-revert policy — GLOBAL to every open strategy (ALLOW_RECOVERY_REVERT).
    # True: when a position (BUY or SELL) is taken out at a LOSS by the protective
    # stop it was opened with, the bot immediately opens the opposite side on the
    # same epic — the market walked through the level the trade was built on, so it
    # follows the turn instead of waiting for a fresh signal on a market it just
    # misread. The revert lifts the long-only gate (the reverse of a long is a
    # short) and the ALLOW_SAME_DAY_REOPEN gate (the epic was just traded), but it
    # is still an automatic open: the auto-open switch, the duplicate-epic gate and
    # the "market closes soon" gate all apply. It is capped at ONE hop — a revert
    # that is itself stopped out is never reverted back, so a choppy market cannot
    # ping-pong the account. See src/execution/gates.py
    # (``should_revert_after_stop_loss``) and BotScheduler._revert_after_stop_loss.
    # False: a stop-out is simply a closed trade; the next open waits for a signal.
    # REQUIRED like the selection names and the same-day policy: no code default,
    # so ``None`` here means "missing from .env" and startup fails with an
    # actionable message (see ``validate_strategy_selection``).
    allow_recovery_revert: bool | None = None

    # Open strategies (open_donchian, open_projection, open_ranking), stop policies
    # (stop_support, stop_atr) and the close profile (close_zoneprofit) keep their
    # parameters as constants on their own classes under src/entry/, src/stops/ and
    # src/exit/ — including the Donchian channel / ATR / Efficiency-Ratio knobs and
    # the market-scanner spread gate (MarketScanner.DEFAULT_MAX_SPREAD_RATIO). Tune
    # them there; only the selection names above live in the environment.

    # Trailing stop (ATR-based chandelier follower)
    # Distance = k x ATR(period); the stop trails k×ATR below the running high
    # and only ever ratchets up. pre/post are the multipliers before/after
    # break-even. They are kept EQUAL (no post-break-even tightening) on purpose:
    # the strategies are trend-followers, and tightening the stop once a trade
    # turns green cut winners off at ~1.5 ATR while losers still ran the full
    # 2.5 ATR — winners ended up smaller than losers. A single consistent width
    # lets winners run, which is the whole point of a Donchian breakout.
    strategy_atr_period: int = 14
    strategy_atr_k_pre: float = 2.5  # multiplier before break-even
    strategy_atr_k_post: float = 2.5  # kept equal: do not tighten after break-even
    strategy_trailing_step_ratio: float = 0.3  # min gain (xATR) before a PUT
    # Noise cushion between the software follower and the broker stop, as a
    # fraction of the current ATR (added on top of one spread). The follower is
    # only acted on at a bid poll, so a transient down-spike that recovers before
    # the next poll never closes the trade; the broker order is a hard resting
    # order that fires on any real-time tick. With only one spread between them,
    # bid noise trips the broker order before the (noise-tolerant) follower gets
    # its chance — closing a trade the software stop would have ridden through.
    # This ATR-scaled cushion pushes the broker stop far enough beyond the
    # follower that only a sustained move (which the follower would honour too)
    # reaches it. 0 restores the old one-spread-only behaviour.
    strategy_broker_stop_noise_atr: float = 0.5

    # The "close_zoneprofit" close profile composes a stop policy (src/stops/) at
    # open with three per-zone stop updaters (src/exit/zones/) — their shaping
    # parameters are constants in the matching modules (not .env): tune them there.
    # The "stop_support" distance anchors the initial stop below a recency-weighted
    # last-hour support (see src/stops/stop_support.py).

    # Position management
    # Minutes before an epic's own market close to force-close a position on it.
    # Applied to the per-epic Epic.market_close_utc when known (IG openingHours).
    # When the close time is unknown there is no time-based force-close at all
    # (no hard global fallback) — the position rides its broker-side stop.
    strategy_close_margin_minutes: int = 5
    # Do not OPEN a new position when the epic's own market closes within this
    # many minutes (on top of ``strategy_close_margin_minutes``). Prevents opening
    # a trade the per-epic close rule would force-close almost immediately —
    # paying the spread for nothing. Only applies to epics whose close time is
    # known; a 24h market (unknown close) is never blocked.
    strategy_open_close_buffer_minutes: int = 60
    # Safety margin added on top of IG's minimum stop distance when placing an
    # order. IG rejects a stop that sits at/inside its minimum-distance rule, and
    # the price drifts between the market snapshot and the order landing, so a
    # stop clamped exactly to the minimum is frequently rejected ("Stop trop
    # près"). Padding the floor by this fraction (0.15 = 15%) absorbs that drift.
    strategy_stop_min_distance_margin: float = 0.15
    # Slippage buffer (fraction of price) used when an open falls back from a
    # MARKET order to a marketable LIMIT on an epic that rejects MARKET orders
    # (typically forwards). The limit is priced this far through the current touch
    # so EXECUTE_AND_ELIMINATE fills the whole size at the best available price;
    # the buffer only caps the acceptable slippage, never the fill price.
    strategy_market_order_limit_slippage: float = 0.002

    # Max margin (EUR) to open one minimum-size BUY; epics above this are dropped
    # from the tradable/streaming set — pointless to analyze (and subscribe to)
    # markets we could never afford to open. Set to 0 to disable the filter.
    max_funds_per_position: float = 5000.0

    # Risk-tier epic selection (see src/markets/risk_tiers.py). When enabled, the
    # ~40 epics kept from the full discovered list are chosen by the euro cost of
    # being wrong on them (``MarketInfo.stop_loss_eur``) rather than by spread
    # diversification alone: the day starts on the smallest markets and only moves
    # up a tier once its REALISED P&L has paid for it. False restores the previous
    # behaviour (diversified pick across the whole tradable set).
    epic_risk_tiers_enabled: bool = True
    # Ascending euro boundaries of the ladder: bounds[i] is tier i's floor and
    # bounds[i + 1] its ceiling, so N bounds describe N - 1 tiers. Tier i unlocks
    # once the day's realised P&L is strictly above bounds[i] — the default reads
    # 0-30 / 30-100 / 100-200 / 200-600 €.
    # Override via EPIC_RISK_TIER_BOUNDS='[0,30,100,200,600]' in .env
    epic_risk_tier_bounds: list[float] = [0.0, 30.0, 100.0, 200.0, 600.0]
    # Follow-up slots: how many epics already traded TODAY stay in the watched /
    # streamed set after their position closed (won or lost), so the day keeps
    # recording what the market the bot picked at time T did after the exit.
    # Ranked most recently closed first; they rank behind the open positions and
    # ahead of the risk tier, and never take more than this many of the ~40
    # slots. Set to 0 to drop a market as soon as its trade is over.
    epic_follow_closed_max: int = 10

    @model_validator(mode="after")
    def _select_ig_credentials(self) -> "Settings":
        """Fill the active IG credentials from the set IG_ENV selects.

        A credential passed directly (ig_api_key=...) is kept as is; any other
        is taken from IG_DEMO_* or IG_LIVE_*. Startup fails with the names of
        the missing variables, so a half-filled set never logs in.
        """
        prefix = self.ig_env.value
        missing: list[str] = []
        for name in ("api_key", "username", "password", "account_id"):
            active = f"ig_{name}"
            if getattr(self, active):
                continue
            value = getattr(self, f"ig_{prefix}_{name}")
            if not value:
                missing.append(f"IG_{prefix.upper()}_{name.upper()}")
            setattr(self, active, value)
        if missing:
            raise ValueError(
                f"IG_ENV={prefix} but these are empty in .env: {', '.join(missing)}"
            )
        return self

    @property
    def ig_base_url(self) -> str:
        """Return the IG API base URL based on environment."""
        if self.ig_env == IGEnvironment.LIVE:
            return "https://api.ig.com/gateway/deal"
        return "https://demo-api.ig.com/gateway/deal"


def get_settings() -> Settings:
    """Create and return application settings."""
    return Settings()
