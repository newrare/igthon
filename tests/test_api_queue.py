"""Tests for the in-memory API call queue (APIQueue).

The underlying IG client is always mocked — these tests never hit the network.
They cover the worker's ordering, retry, rate-limit-resume and 3-strike logic.
"""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from src.core.api.client import IGAPIError
from src.core.api_guard import APIGuard
from src.core.api_queue import (
    MARKET_ORDER_NOT_SUPPORTED_CODE,
    APIQueue,
    Priority,
    QueueStatus,
)


def _ig_error(status_code: int, ig_error_code: str = "") -> IGAPIError:
    """Build an IGAPIError mimicking a failed IG call with the given status."""
    request = httpx.Request("GET", "https://demo-api.ig.com/gateway/deal/x")
    response = httpx.Response(status_code, request=request)
    return IGAPIError(
        "boom", request=request, response=response, ig_error_code=ig_error_code
    )


def _make_queue(client, **kwargs) -> APIQueue:
    """Build a queue with no guard and zero retry margin (fast tests)."""
    kwargs.setdefault("retry_margin_seconds", 0)
    return APIQueue(client, guard=None, **kwargs)


@pytest.mark.asyncio
async def test_result_is_returned_to_producer():
    """A successful GET resolves the awaited future with the parsed JSON."""
    client = AsyncMock()
    client.get = AsyncMock(return_value={"ok": 1})
    queue = _make_queue(client)
    await queue.start()
    try:
        result = await queue.get("/accounts", version=1)
        assert result == {"ok": 1}
        stats = queue.stats()
        assert stats.succeeded == 1
        assert stats.failed == 0
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_urgent_priority_jumps_ahead_of_normal():
    """An URGENT call enqueued last is processed before queued NORMAL calls."""
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_get(
        endpoint, *, version=1, suppress_error_logging=False, expect_not_found=False
    ):
        order.append(endpoint)
        if endpoint == "/blocker":
            started.set()
            await release.wait()
        return {"endpoint": endpoint}

    client = AsyncMock()
    client.get = AsyncMock(side_effect=fake_get)
    queue = _make_queue(client)
    await queue.start()
    try:
        # Worker picks up the blocker and stalls on it while we fill the queue.
        blocker = asyncio.ensure_future(queue.get("/blocker"))
        await started.wait()

        n1 = asyncio.ensure_future(queue.get("/n1", priority=Priority.NORMAL))
        n2 = asyncio.ensure_future(queue.get("/n2", priority=Priority.NORMAL))
        urgent = asyncio.ensure_future(queue.get("/urgent", priority=Priority.URGENT))
        await asyncio.sleep(0)  # let the enqueues register

        release.set()
        await asyncio.gather(blocker, n1, n2, urgent)

        # After the blocker, URGENT runs before the two NORMAL calls (FIFO within).
        assert order == ["/blocker", "/urgent", "/n1", "/n2"]
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_get_retried_up_to_max_then_marked_error():
    """A GET that keeps failing transiently is retried, then abandoned (3 strikes)."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_ig_error(500, "server.error"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.get("/prices/X/MINUTE/2", version=2)

        stats = queue.stats()
        assert stats.failed == 1
        assert stats.retried == 2  # 2 retries before the 3rd-and-final attempt
        assert client.get.await_count == 3

        recent = queue.recent()
        assert recent[0].status == QueueStatus.ERROR.value
        assert recent[0].attempts == 3
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_write_is_not_retried():
    """A POST (order) failing on a business error is abandoned immediately."""
    client = AsyncMock()
    client.post = AsyncMock(side_effect=_ig_error(500, "server.error"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.post("/positions/otc", {"epic": "X"}, version=2)

        stats = queue.stats()
        assert stats.failed == 1
        assert stats.retried == 0
        assert client.post.await_count == 1  # no retry on writes
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_client_error_4xx_is_not_retried():
    """A 4xx (e.g. data-allowance 403) won't be fixed by retrying — fail fast."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_ig_error(403, "some.account.limit"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.get("/prices/X/MINUTE/2", version=2)
        assert client.get.await_count == 1
        assert queue.stats().retried == 0
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_suppressed_probe_is_not_retried():
    """Probe calls (batch bisection) fail fast so the caller can isolate them."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_ig_error(500, "Transformation failure"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.get(
                "/markets?epics=BAD", version=1, suppress_error_logging=True
            )
        assert client.get.await_count == 1  # no retry for probes
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_rate_limit_waits_then_resumes_without_counting_a_strike():
    """A quota error pauses-and-resumes the call without consuming a retry strike."""
    quota = _ig_error(403, "error.public-api.exceeded-api-key-allowance")
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[quota, {"ok": 1}])
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        result = await queue.get("/accounts", version=1)
        assert result == {"ok": 1}

        stats = queue.stats()
        assert stats.rate_limited == 1
        assert stats.succeeded == 1
        assert stats.failed == 0
        assert client.get.await_count == 2

        recent = queue.recent()
        assert recent[0].status == QueueStatus.DONE.value
        assert recent[0].attempts == 1  # the rate-limit hit was not counted
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_abandoned_call_recorded_in_error_log_with_full_details():
    """An abandoned call lands in the persistent error log with route + full error."""
    client = AsyncMock()
    client.post = AsyncMock(side_effect=_ig_error(400, "validation.failed"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.post("/positions/otc", {"epic": "X"}, version=2, label="open X")

        errors = queue.errors()
        assert len(errors) == 1
        e = errors[0]
        assert e.label == "open X"
        assert e.method == "POST"
        assert e.endpoint == "/positions/otc"
        assert e.version == 2
        assert e.http_status == 400
        assert e.ig_error_code == "validation.failed"
        assert "boom" in e.error
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_abandoned_call_mirrored_to_durable_error_log(monkeypatch):
    """Besides the in-memory buffer, an abandoned call is written to the durable
    file-backed error log via recorder.log_api_error."""
    recorded: list[dict] = []
    monkeypatch.setattr(
        "src.core.api_queue.log_api_error",
        lambda **kw: recorded.append(kw),
    )
    client = AsyncMock()
    client.post = AsyncMock(side_effect=_ig_error(400, "validation.failed"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.post("/positions/otc", {"epic": "X"}, version=2, label="open X")
    finally:
        await queue.stop()

    assert len(recorded) == 1
    e = recorded[0]
    assert e["method"] == "POST"
    assert e["endpoint"] == "/positions/otc"
    assert e["version"] == 2
    assert e["http_status"] == 400
    assert e["ig_error_code"] == "validation.failed"
    assert e["label"] == "open X"
    assert "boom" in e["error"]


@pytest.mark.asyncio
async def test_expected_404_warns_and_stays_out_of_error_log(caplog):
    """An expect_not_found 404 (confirm poll for a deal the broker already
    closed) is a legitimate outcome: warn, don't error, keep it out of the log."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_ig_error(404, "error.service.execution.find"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with caplog.at_level("WARNING", logger="src.core.api_queue"):
            with pytest.raises(IGAPIError):
                await queue.get(
                    "/confirms/REF",
                    version=1,
                    expect_not_found=True,
                    label="open X: confirm",
                )
        # Expected 404 → not an actionable failure: excluded from the error log.
        assert queue.errors() == []
        # ...and logged at WARNING, never ERROR.
        abandoned = [r for r in caplog.records if "ABANDONED" in r.getMessage()]
        assert abandoned and all(r.levelname == "WARNING" for r in abandoned)
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_expected_404_flag_only_downgrades_404(caplog):
    """expect_not_found only tolerates a 404 — any other error still errors and
    is recorded, so a genuine failure on the same call is not silenced."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_ig_error(403, "some.auth.failure"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.get("/confirms/REF", version=1, expect_not_found=True)
        assert len(queue.errors()) == 1
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_expected_market_rejection_warns_and_stays_out_of_error_log(caplog):
    """A MARKET-order rejection the caller recovers from (retry as LIMIT) is a
    legitimate outcome when expect_market_order_rejection is set: warn, don't
    error, keep it out of the persistent error log."""
    client = AsyncMock()
    client.post = AsyncMock(side_effect=_ig_error(400, MARKET_ORDER_NOT_SUPPORTED_CODE))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with caplog.at_level("WARNING", logger="src.core.api_queue"):
            with pytest.raises(IGAPIError):
                await queue.post(
                    "/positions/otc",
                    {"orderType": "MARKET"},
                    version=2,
                    expect_market_order_rejection=True,
                    label="open X: order",
                )
        assert queue.errors() == []
        abandoned = [r for r in caplog.records if "ABANDONED" in r.getMessage()]
        assert abandoned and all(r.levelname == "WARNING" for r in abandoned)
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_market_rejection_flag_only_downgrades_that_code(caplog):
    """expect_market_order_rejection only tolerates the not-supported code — any
    other rejection on the same POST still errors and is recorded."""
    client = AsyncMock()
    client.post = AsyncMock(
        side_effect=_ig_error(400, "error.trading.otc.insufficient")
    )
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.post(
                "/positions/otc",
                {"orderType": "MARKET"},
                version=2,
                expect_market_order_rejection=True,
            )
        assert len(queue.errors()) == 1
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_probe_failure_excluded_from_error_log():
    """Probe (bisection) failures are expected — they stay out of the error log."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_ig_error(500, "Transformation failure"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.get(
                "/markets?epics=BAD", version=1, suppress_error_logging=True
            )
        assert queue.errors() == []
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_clear_errors_empties_the_error_log():
    """clear_errors() drops every recorded error (UI 'Clear' button)."""
    client = AsyncMock()
    client.post = AsyncMock(side_effect=_ig_error(400, "validation.failed"))
    queue = _make_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(IGAPIError):
            await queue.post("/positions/otc", {"epic": "X"}, version=2)
        assert len(queue.errors()) == 1
        queue.clear_errors()
        assert queue.errors() == []
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_error_log_is_bounded_by_errors_size():
    """The error buffer is a bounded ring buffer keeping only the newest entries."""
    client = AsyncMock()
    client.post = AsyncMock(side_effect=_ig_error(400, "validation.failed"))
    queue = _make_queue(client, max_attempts=3, errors_size=2)
    await queue.start()
    try:
        for i in range(4):
            with pytest.raises(IGAPIError):
                await queue.post(
                    "/positions/otc", {"i": i}, version=2, label=f"call {i}"
                )
        errors = queue.errors()
        assert len(errors) == 2
        # Newest first; only the last two survive.
        assert errors[0].label == "call 3"
        assert errors[1].label == "call 2"
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_guard_wait_until_ready_returns_when_idle():
    """wait_until_ready returns immediately when the guard is not blocked."""
    guard = APIGuard(max_per_minute=25, max_per_second=3)
    await asyncio.wait_for(guard.wait_until_ready(), timeout=1.0)


@pytest.mark.asyncio
async def test_guard_wait_until_ready_waits_while_blocked():
    """wait_until_ready blocks while the guard is in BLOCKED state, then returns."""
    guard = APIGuard(max_per_minute=25, max_per_second=3)
    guard.on_ig_error("error.request.too.frequent")
    assert not guard.is_available

    with pytest.raises(asyncio.TimeoutError):
        # Still blocked (120s cooldown) — must not return yet.
        await asyncio.wait_for(guard.wait_until_ready(), timeout=0.3)


# ------------------------------------------------------------- network outage


def _network_error(message: str = "[Errno 8] nodename nor servname provided"):
    """A call that got no HTTP answer at all (DNS failure)."""
    return httpx.ConnectError(message)


def _offline_queue(client, **kwargs) -> APIQueue:
    """A queue whose network retries do not wait (fast tests)."""
    kwargs.setdefault("network_retry_delay_seconds", 0)
    return _make_queue(client, **kwargs)


@pytest.mark.asyncio
async def test_network_outage_is_announced_once_and_never_as_an_error(caplog):
    """The host is offline: one WARNING, no ERROR, nothing in the error log."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_network_error())
    queue = _offline_queue(client, max_attempts=3)
    await queue.start()
    try:
        with caplog.at_level("DEBUG", logger="src.core.api_queue"):
            for _ in range(3):
                with pytest.raises(httpx.ConnectError):
                    await queue.get("/positions", version=2, label="sync")

        assert [r for r in caplog.records if r.levelname == "ERROR"] == []
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "network unreachable" in warnings[0].getMessage()
        assert queue.errors() == []
        assert queue.stats().failed == 3
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_only_the_call_that_found_the_outage_retries():
    """The first read retries its 3 attempts; later reads fail fast (1 attempt)."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=_network_error())
    queue = _offline_queue(client, max_attempts=3)
    await queue.start()
    try:
        with pytest.raises(httpx.ConnectError):
            await queue.get("/positions", version=2)
        assert client.get.await_count == 3

        with pytest.raises(httpx.ConnectError):
            await queue.get("/positions", version=2)
        assert client.get.await_count == 4
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_network_retry_waits_between_attempts(monkeypatch):
    """Attempts are spaced out instead of landing in the same millisecond."""
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("src.core.api_queue.asyncio.sleep", fake_sleep)
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[_network_error(), _network_error(), {"ok": 1}])
    queue = _make_queue(client, max_attempts=3, network_retry_delay_seconds=2)
    await queue.start()
    try:
        assert await queue.get("/positions", version=2) == {"ok": 1}
        assert delays == [2, 4]
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_network_recovery_is_announced_and_restores_retries(caplog):
    """The first answer from IG ends the outage; the next one starts afresh."""
    client = AsyncMock()
    client.get = AsyncMock(
        side_effect=[_network_error()] * 4 + [{"ok": 1}] + [_network_error()] * 3
    )
    queue = _offline_queue(client, max_attempts=3)
    await queue.start()
    try:
        with caplog.at_level("INFO", logger="src.core.api_queue"):
            for _ in range(2):  # 3 attempts (probe) + 1 (fail fast)
                with pytest.raises(httpx.ConnectError):
                    await queue.get("/positions", version=2)
            assert await queue.get("/positions", version=2) == {"ok": 1}

        back = [r for r in caplog.records if "network back" in r.getMessage()]
        assert len(back) == 1
        assert back[0].levelname == "INFO"
        assert "2 read(s) dropped" in back[0].getMessage()

        # A new outage is a new one: its first call retries again.
        with pytest.raises(httpx.ConnectError):
            await queue.get("/positions", version=2)
        assert client.get.await_count == 8
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_write_lost_to_a_network_outage_is_still_an_error(caplog):
    """An order that could not be sent is a real failure, outage or not."""
    client = AsyncMock()
    client.post = AsyncMock(side_effect=_network_error())
    queue = _offline_queue(client)
    await queue.start()
    try:
        with caplog.at_level("WARNING", logger="src.core.api_queue"):
            with pytest.raises(httpx.ConnectError):
                await queue.post("/positions/otc", {"epic": "X"}, version=2)

        abandoned = [r for r in caplog.records if "ABANDONED" in r.getMessage()]
        assert [r.levelname for r in abandoned] == ["ERROR"]
        assert len(queue.errors()) == 1
        assert client.post.await_count == 1  # a write is never retried
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_error_without_a_message_is_named_by_its_class():
    """``httpx.ReadError()`` has an empty ``str`` — the log names the class."""
    client = AsyncMock()
    client.post = AsyncMock(side_effect=httpx.ReadError(""))
    queue = _offline_queue(client)
    await queue.start()
    try:
        with pytest.raises(httpx.ReadError):
            await queue.post("/positions/otc", {"epic": "X"}, version=2)
        assert queue.errors()[0].error == "ReadError"
        assert queue.recent()[0].last_error == "ReadError"
    finally:
        await queue.stop()
