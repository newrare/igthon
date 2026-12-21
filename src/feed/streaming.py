"""Lightstreamer streaming client for live IG candle data.

Replaces the historical ``/prices`` polling as the source of live price data.
The IG REST ``/prices`` endpoint consumes a weekly *historical-data-point*
allowance (separate from the request-rate limits) and is not designed for live
polling; the Lightstreamer feed does not touch that allowance.

Design notes:
- ``lightstreamer-client-lib`` delivers updates on **background threads**. Every
  mutation of the shared :class:`~src.feed.price_buffer.PriceBuffer` is
  marshalled back onto the asyncio event loop via ``loop.call_soon_threadsafe``,
  so the buffer keeps its single-threaded (event-loop-only) invariant.
- The streaming server does not accept OAuth tokens: we exchange the OAuth
  bearer for the legacy ``CST`` / ``X-SECURITY-TOKEN`` via
  :meth:`~src.core.api.session.IGSession.fetch_session_tokens` and connect with
  ``password = "CST-{cst}|XST-{xst}"``.
- IG allows at most **40 simultaneous subscriptions per connection**; opening
  several connections breaches IG's terms. ``set_epics`` truncates defensively.
- Only **consolidated** candles (``CONS_END == "1"``) are forwarded. IG also sends
  sub-second frames updating the forming bar; they are dropped, and that filter is
  **load-bearing** rather than an optimisation — see :class:`_CandleListener`.
- The CHART feed quotes some instruments in points (dealing price × scaling
  factor) and which ones is not stable, so every candle is brought back to the
  **dealing scale** before it is buffered or stored — see
  :meth:`IGStreamingClient.set_reference_prices`.
- A completed candle is the application's price *event*: besides the buffer and the
  durable store, it notifies the listeners registered with
  :meth:`IGStreamingClient.add_candle_listener`, which is how position management
  runs on data arrival instead of on a fixed clock (see ``docs/DATAFLOW.md`` §5).

The module stays importable when ``lightstreamer-client-lib`` is absent (e.g.
``streaming_enabled=False`` deployments or CI) — the import is guarded and the
base listener classes degrade to ``object``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.core.api.client import describe_error, is_network_error
from src.feed.price_buffer import Candle, rescale_candle, stream_price_divisor

if TYPE_CHECKING:
    from src.core.api.client import IGClient
    from src.core.config import Settings
    from src.feed.price_buffer import PriceBuffer

logger = logging.getLogger(__name__)

try:  # pragma: no cover - exercised only when the optional lib is installed
    from lightstreamer.client import (  # type: ignore[import-not-found]
        ClientListener,
        LightstreamerClient,
        Subscription,
        SubscriptionListener,
    )

    _HAS_LIGHTSTREAMER = True
except ImportError:  # pragma: no cover - import-time fallback
    LightstreamerClient = None  # type: ignore[assignment,misc]
    Subscription = None  # type: ignore[assignment,misc]
    SubscriptionListener = object  # type: ignore[assignment,misc]
    ClientListener = object  # type: ignore[assignment,misc]
    _HAS_LIGHTSTREAMER = False

# IG CHART candle fields (bid/offer OHLC + volume + update time + consolidation).
_FIELDS: list[str] = [
    "BID_OPEN",
    "BID_HIGH",
    "BID_LOW",
    "BID_CLOSE",
    "OFR_OPEN",
    "OFR_HIGH",
    "OFR_LOW",
    "OFR_CLOSE",
    "LTV",
    "UTM",
    "CONS_END",
    "CONS_TICK_COUNT",
]

# IG exposes its CHART/MARKET adapters through the default adapter set.
_ADAPTER_SET = "DEFAULT"

# Disconnect states that warrant our own reconnect (refreshing the session
# tokens), as opposed to states the library recovers from on its own.
_RECONNECT_STATUSES: frozenset[str] = frozenset(
    {"DISCONNECTED", "DISCONNECTED:WILL-RETRY"}
)


def _utm_to_datetime(utm: str | int) -> datetime:
    """Convert an IG ``UTM`` field (epoch milliseconds) to a UTC datetime."""
    return datetime.fromtimestamp(int(utm) / 1000, tz=UTC)


def _parse_stream_candle(get: Callable[[str], str | None]) -> Candle | None:
    """Build a :class:`Candle` from a field getter (``ItemUpdate.getValue``).

    Returns ``None`` if any required field is missing or unparseable — on a
    ``CONS_END=1`` frame all OHLC fields are expected to be present.
    """
    try:
        utm = get("UTM")
        if utm is None:
            return None
        return Candle(
            timestamp=_utm_to_datetime(utm),
            bid_open=float(get("BID_OPEN")),  # type: ignore[arg-type]
            bid_close=float(get("BID_CLOSE")),  # type: ignore[arg-type]
            bid_high=float(get("BID_HIGH")),  # type: ignore[arg-type]
            bid_low=float(get("BID_LOW")),  # type: ignore[arg-type]
            offer_open=float(get("OFR_OPEN")),  # type: ignore[arg-type]
            offer_close=float(get("OFR_CLOSE")),  # type: ignore[arg-type]
            offer_high=float(get("OFR_HIGH")),  # type: ignore[arg-type]
            offer_low=float(get("OFR_LOW")),  # type: ignore[arg-type]
            volume=int(float(get("LTV") or 0)),
        )
    except (TypeError, ValueError):
        return None


class _CandleListener(SubscriptionListener):  # type: ignore[misc,valid-type]
    """Per-epic subscription listener; runs on Lightstreamer worker threads."""

    def __init__(self, streaming: IGStreamingClient, epic: str) -> None:
        self._streaming = streaming
        self._epic = epic

    def onItemUpdate(self, update: Any) -> None:  # noqa: N802 - lib callback name
        # Only act on a finished (consolidated) candle. This filter is REQUIRED for
        # correctness, not just to save work: every frame of a given minute carries
        # the same ``UTM``, and both write paths downstream deduplicate on a
        # STRICTLY INCREASING timestamp (``PriceBuffer.append_candles``,
        # ``CandleStore.save``). Forwarding partial frames would therefore store the
        # first sample of each minute and make the finished candle fail the ``>``
        # test — the whole history silently degrading to start-of-minute prices with
        # no error anywhere. Sub-minute reactivity must be a separate channel that
        # never writes into the candle history (see docs/DATAFLOW.md §6-7).
        if update.getValue("CONS_END") != "1":
            return
        candle = _parse_stream_candle(update.getValue)
        if candle is None:
            return
        loop = self._streaming.loop
        if loop is not None:
            loop.call_soon_threadsafe(self._streaming.on_candle, self._epic, candle)


class _StatusListener(ClientListener):  # type: ignore[misc,valid-type]
    """Client-level listener bridging status changes onto the event loop."""

    def __init__(self, streaming: IGStreamingClient) -> None:
        self._streaming = streaming

    def onStatusChange(self, status: str) -> None:  # noqa: N802 - lib callback name
        loop = self._streaming.loop
        if loop is not None:
            loop.call_soon_threadsafe(self._streaming.handle_status, status)


class IGStreamingClient:
    """Streams live IG candles into a :class:`PriceBuffer` via Lightstreamer.

    A single connection carries one ``CHART:{epic}:{scale}`` MERGE subscription
    per tracked epic. Completed candles (``CONS_END=1``) are appended to the
    buffer and, optionally, persisted via ``on_candle_persist``.
    """

    def __init__(
        self,
        client: IGClient,
        buffer: PriceBuffer,
        settings: Settings,
        *,
        scale: str | None = None,
        adapter_set: str = _ADAPTER_SET,
        on_candle_persist: Callable[[str, list[Candle]], Awaitable[Any]] | None = None,
        verify_price_scale: bool = False,
    ) -> None:
        self._client = client
        self._buffer = buffer
        self._settings = settings
        self._scale = scale or settings.streaming_resolution
        self._adapter_set = adapter_set
        self._on_candle_persist = on_candle_persist
        # Synchronous observers notified after each completed candle is buffered
        # (see ``add_candle_listener``).
        self._candle_listeners: list[Callable[[str, Candle], None]] = []
        # Dealing-scale reference price per epic (REST snapshot bid), and the
        # divisor last measured against it (see ``set_reference_prices``).
        self._reference_prices: dict[str, float] = {}
        self._stream_divisors: dict[str, float] = {}
        # When True a candle whose scale cannot be measured (no snapshot yet and
        # an empty buffer — the first seconds after a cold start) is not stored:
        # one candle on the wrong scale poisons every indicator of that epic for
        # the whole buffer window, a missing minute costs nothing.
        self._verify_price_scale = verify_price_scale
        self._unverified: set[str] = set()  # epics already warned about

        self._loop: asyncio.AbstractEventLoop | None = None
        self._ls: Any = None  # LightstreamerClient instance once connected
        self._subscriptions: dict[str, Any] = {}
        self._subscribed_epics: set[str] = set()

        self._started = False
        self._connected = False
        self._reconnecting = False
        self._reconnect_delay = 1
        self._reconnect_lock = asyncio.Lock()

    # ------------------------------------------------------------------ accessors

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """Event loop captured at :meth:`start` (used by the thread bridge)."""
        return self._loop

    @property
    def is_connected(self) -> bool:
        """True while the Lightstreamer session is in a CONNECTED state."""
        return self._connected

    @property
    def subscribed_epics(self) -> list[str]:
        """Epics currently subscribed to the stream."""
        return sorted(self._subscribed_epics)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Capture the loop, fetch session tokens, and connect (idempotent)."""
        if self._started:
            return
        if not _HAS_LIGHTSTREAMER:
            raise RuntimeError(
                "lightstreamer-client-lib is not installed — "
                "set streaming_enabled=False or install the dependency."
            )
        self._loop = asyncio.get_running_loop()
        self._started = True
        await self._connect()

    async def stop(self) -> None:
        """Unsubscribe everything and disconnect."""
        self._started = False
        for epic in list(self._subscribed_epics):
            self._unsubscribe_epic(epic)
        await self._teardown_client()
        logger.info("Streaming stopped")

    async def set_epics(self, epics: list[str]) -> None:
        """Reconcile the active subscriptions with ``epics`` (diff sub/unsub).

        Truncates to ``streaming_max_epics`` (IG's per-connection cap) and logs
        when epics are dropped by the cap.
        """
        desired = list(dict.fromkeys(epics))  # dedupe, preserve order
        cap = self._settings.streaming_max_epics
        if len(desired) > cap:
            logger.warning(
                "Streaming: %d epics requested, capping to %d (IG subscription "
                "limit) — dropping %d",
                len(desired),
                cap,
                len(desired) - cap,
            )
            desired = desired[:cap]

        desired_set = set(desired)
        for epic in self._subscribed_epics - desired_set:
            self._unsubscribe_epic(epic)
        for epic in desired:
            if epic not in self._subscribed_epics:
                self._subscribe_epic(epic)
        logger.info(
            "Streaming: now subscribed to %d epics", len(self._subscribed_epics)
        )

    async def resubscribe(self, epic: str) -> bool:
        """Force a fresh subscription for ``epic`` (drop the old one, re-add).

        Used by the open-position feed watchdog to recover a Lightstreamer
        subscription that silently stalled (no candle updates) without a global
        disconnect — :meth:`set_epics` alone cannot, as it skips epics already in
        ``_subscribed_epics``. No-op (returns ``False``) when offline; the next
        reconnect re-subscribes everything anyway.
        """
        if self._ls is None or not self._connected:
            return False
        sub = self._subscriptions.pop(epic, None)
        if sub is not None:
            try:
                self._ls.unsubscribe(sub)
            except Exception:  # pragma: no cover - defensive
                logger.debug("Streaming: error unsubscribing %s", epic, exc_info=True)
        self._subscribed_epics.discard(epic)
        self._subscribe_epic(epic)
        logger.warning("Streaming: force-resubscribed stalled epic %s", epic)
        return True

    async def ensure_connected(self, *, force: bool = False) -> bool:
        """Watchdog entry point: reconnect the session if it is down (or ``force``).

        Reconnection is normally driven by the Lightstreamer status callback
        (:meth:`handle_status`), but only for the specific ``_RECONNECT_STATUSES``.
        A client that resumes from laptop sleep or a network change can sit in a
        state that never triggers that path (e.g. ``DISCONNECTED:TRYING-RECOVERY``
        the library never resolves), leaving the feed dark. A periodic watchdog
        calls this to recover proactively rather than waiting on the library.

        Idempotent and cheap to poll: a no-op when already connected (unless
        ``force``), when the client was never started, or when a reconnect is
        already in flight — the ``_reconnecting`` guard coalesces with the
        callback path and any concurrent call. Otherwise it drives the same
        teardown + reconnect + re-subscribe path as the status listener. Returns
        whether the session is connected afterwards.
        """
        if not self._started:
            return False
        if self.is_connected and not force:
            return True
        if self._reconnecting:
            return False  # a reconnect is already running — let it finish
        self._reconnecting = True
        await self._reconnect(force=force)
        return self.is_connected

    # ------------------------------------------------------------------ internals

    async def _connect(self) -> None:
        """Open a fresh Lightstreamer session using current session tokens."""
        endpoint = self._client.session.lightstreamer_endpoint
        if not endpoint:
            raise RuntimeError(
                "No lightstreamerEndpoint available — was the v3 login performed?"
            )
        cst, xst = await self._client.session.fetch_session_tokens(self._client.http)

        ls = LightstreamerClient(endpoint, self._adapter_set)
        ls.connectionDetails.setUser(self._client.session.account_id)
        ls.connectionDetails.setPassword(f"CST-{cst}|XST-{xst}")
        ls.addListener(_StatusListener(self))
        self._ls = ls
        ls.connect()
        logger.info(
            "Streaming connecting to %s as account %s",
            endpoint,
            self._client.session.account_id,
        )

    async def _teardown_client(self) -> None:
        """Disconnect the current client and drop subscription objects."""
        if self._ls is not None:
            try:
                self._ls.disconnect()
            except Exception:  # pragma: no cover - defensive
                logger.debug("Streaming: error during disconnect", exc_info=True)
        self._ls = None
        self._subscriptions.clear()
        self._connected = False

    def _make_subscription(self, epic: str) -> Any:
        """Create a MERGE candle subscription for ``epic``."""
        item = f"CHART:{epic}:{self._scale}"
        sub = Subscription("MERGE", [item], _FIELDS)
        sub.addListener(_CandleListener(self, epic))
        return sub

    def _subscribe_epic(self, epic: str) -> None:
        """Subscribe a single epic (no-op if already subscribed or offline)."""
        self._subscribed_epics.add(epic)
        if self._ls is None or epic in self._subscriptions:
            return
        sub = self._make_subscription(epic)
        self._ls.subscribe(sub)
        self._subscriptions[epic] = sub

    def _unsubscribe_epic(self, epic: str) -> None:
        """Unsubscribe a single epic and forget it."""
        self._subscribed_epics.discard(epic)
        sub = self._subscriptions.pop(epic, None)
        if sub is not None and self._ls is not None:
            try:
                self._ls.unsubscribe(sub)
            except Exception:  # pragma: no cover - defensive
                logger.debug("Streaming: error unsubscribing %s", epic, exc_info=True)

    def add_candle_listener(self, callback: Callable[[str, Candle], None]) -> None:
        """Register an observer notified after each completed candle is buffered.

        The callback runs **on the event loop**, synchronously, once per completed
        candle and *after* the buffer has been updated — so an observer that wants
        to act on the new price can read it straight from the buffer. It must not
        block: schedule any real work as a task (this is exactly what the
        scheduler's debounced monitoring trigger does).

        This is the seam that makes the application event-driven: price data is what
        announces itself, rather than a clock going out to look for it.
        """
        self._candle_listeners.append(callback)

    def set_reference_prices(self, prices: dict[str, float]) -> None:
        """Record the dealing-scale price of each epic (REST snapshot bid).

        The CHART feed quotes some instruments in points — the dealing price
        times the scaling factor — while every level sent to or read from the
        REST API is the dealing price. A stop computed from point-quoted candles
        lands 100 or 10 000 times too far and IG bounces the order. Each incoming
        candle is therefore compared with this reference and divided by the power
        of ten that separates them
        (:func:`~src.feed.price_buffer.stream_price_divisor`), so the buffer, the
        ``candle`` table and everything computed from them stay on the scale the
        orders are placed on.

        Merged into what is already known: a refresh that omits an epic does not
        forget its reference. Non-positive prices are ignored.
        """
        self._reference_prices.update(
            {epic: float(price) for epic, price in prices.items() if price > 0}
        )

    def unverified_epics(self) -> list[str]:
        """Epics whose candles are being dropped for want of a reference price."""
        return sorted(self._unverified)

    def _to_dealing_scale(self, epic: str, candle: Candle) -> Candle | None:
        """``candle`` on the dealing scale (see :meth:`set_reference_prices`).

        The reference is the REST snapshot when the epic has one, otherwise the
        newest buffered candle, which is already on the dealing scale. With
        neither there is nothing to measure against: the candle is kept as it
        came, or dropped (``None``) when the client was built with
        ``verify_price_scale``.
        """
        reference = self._reference_prices.get(epic)
        if reference is None:
            buf = self._buffer.get(epic)
            last = buf.last if buf else None
            reference = last.bid_close if last else None
        if reference is None:
            if self._verify_price_scale:
                if epic not in self._unverified:
                    self._unverified.add(epic)
                    logger.warning(
                        "Streaming: no reference price for %s yet — its candles "
                        "are not stored until one is known",
                        epic,
                    )
                return None
            return candle
        self._unverified.discard(epic)
        divisor = stream_price_divisor(candle.bid_close, reference)
        if divisor != self._stream_divisors.get(epic, 1.0):
            logger.info(
                "Streaming: %s is streamed at %g x its dealing price — candles "
                "rescaled",
                epic,
                divisor,
            )
            self._stream_divisors[epic] = divisor
        return rescale_candle(candle, divisor)

    def on_candle(self, epic: str, candle: Candle) -> None:
        """Feed a completed candle into the buffer (runs on the event loop)."""
        scaled = self._to_dealing_scale(epic, candle)
        if scaled is None:
            return
        candle = scaled
        self._buffer.append_candles(epic, [candle])
        if self._on_candle_persist is not None:
            asyncio.ensure_future(self._persist(epic, candle))
        # Notified last, so listeners always observe an up-to-date buffer. A
        # misbehaving observer must never break the feed or stop the others.
        for listener in self._candle_listeners:
            try:
                listener(epic, candle)
            except Exception:  # pragma: no cover - defensive
                logger.exception("Streaming: candle listener failed for %s", epic)

    async def _persist(self, epic: str, candle: Candle) -> None:
        """Persist a candle via the configured callback, swallowing errors."""
        try:
            await self._on_candle_persist(epic, [candle])  # type: ignore[misc]
        except Exception:  # pragma: no cover - persistence must not crash the bridge
            logger.exception("Streaming: failed to persist candle for %s", epic)

    def handle_status(self, status: str) -> None:
        """Process a connection status change (runs on the event loop)."""
        logger.debug("Streaming status: %s", status)
        if status.startswith("CONNECTED"):
            self._connected = True
            return
        self._connected = False
        if self._started and status in _RECONNECT_STATUSES and not self._reconnecting:
            self._reconnecting = True
            asyncio.ensure_future(self._reconnect())

    async def _reconnect(self, *, force: bool = False) -> None:
        """Rebuild the session with fresh tokens and re-subscribe all epics.

        Skipped when the session came back on its own during the backoff sleep
        (unless ``force``): the library recovers most ``WILL-RETRY`` drops within
        a second, and tearing that fresh session down cost a token call, a feed
        gap and 40 re-subscriptions each time.
        """
        async with self._reconnect_lock:
            try:
                await asyncio.sleep(self._reconnect_delay)
                if self._connected and not force:
                    logger.debug(
                        "Streaming: session recovered on its own — no reconnect"
                    )
                    return
                logger.warning(
                    "Streaming: reconnecting and re-subscribing %d epics",
                    len(self._subscribed_epics),
                )
                await self._teardown_client()
                await self._connect()
                # Snapshot taken after the awaits: a market added by
                # ``set_epics`` while the session was rebuilt is in the set and
                # must be subscribed on the new client too.
                for epic in list(self._subscribed_epics):
                    self._subscribe_epic(epic)
                self._reconnect_delay = 1
                logger.info("Streaming: reconnected")
            except Exception as exc:
                self._reconnect_delay = min(
                    self._reconnect_delay * 2,
                    self._settings.streaming_reconnect_max_backoff_seconds,
                )
                if is_network_error(exc):
                    # No route to IG (host resuming from sleep, Wi-Fi change):
                    # expected and retried by the health check — no traceback.
                    logger.warning(
                        "Streaming: reconnect failed, network unreachable (%s); "
                        "next attempt backs off to %ss",
                        describe_error(exc),
                        self._reconnect_delay,
                    )
                else:
                    logger.exception(
                        "Streaming: reconnect failed; next attempt backs off to %ss",
                        self._reconnect_delay,
                    )
            finally:
                self._reconnecting = False
