"""Session hours — when each market stops quoting, learned from its own candles.

IG does not expose a market's schedule: ``instrument.openingHours`` comes back
``null`` on ``/markets/{epic}`` for every epic of this account, so
``Epic.market_close_utc`` is never filled. The only place the schedule shows is
the price history itself: a market that closes stops producing 1-minute candles
at the same minute, day after day.

:func:`learn_session_closes` reads that pattern. A candle gap counts as a close
only when it cannot be explained by the collector:

* the other epics kept ticking right after it (the bot was running), and
* no group of epics joined the stream at that minute (a watched-list swap drops
  some markets and adds others at the same instant — a real close adds none).

A close is kept when it recurs on at least :data:`MIN_CLOSE_DAYS` days and wins
the recent days on which the question was observable: a day the market traded
straight through that minute counts against it. Judging on the most recent days
is what lets a learned time follow a daylight-saving shift on its own.

The result is **informative only**. It feeds the dashboard ("how long do I have
to close or lift my stop tonight") and is deliberately kept out of
``Epic.market_close_utc``, which drives the force-close and pre-close gates: a
schedule inferred from history must never close or block a trade by itself.

This module is pure — no database, no file, no IG call. The candle minutes come
from :meth:`src.feed.candle_store.CandleStore.candle_minutes`.
"""

from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

MINUTES_PER_DAY = 1440

# Minutes without a candle before a market is considered to have stopped quoting.
GAP_MINUTES = 15
# Candles the *other* epics must produce in the ``GAP_MINUTES`` after a gap opens
# for the collector to be considered alive (else the gap is a bot outage).
ALIVE_CANDLES = 15
# Epics (re)joining the stream around a gap that mark it as a watched-list swap.
SWAP_JOINS = 3
# Close times are rounded up to this grid: the last candle of a 18:30 close is
# stamped 18:29 on a liquid market and a few minutes earlier on a thin one.
ROUND_MINUTES = 5
# Distinct days a close must be seen on before it is trusted.
MIN_CLOSE_DAYS = 3
# Most recent observable days a close is judged on, and the share it must win.
RECENT_DAYS = 8
MIN_CLOSE_SHARE = 0.75
# A market seen quoting again within this many minutes only paused; beyond it the
# close is the end of its day.
MAX_PAUSE_MINUTES = 240


@dataclass(frozen=True, slots=True)
class SessionClose:
    """One recurring daily close of a market."""

    # Minute of the UTC day at which the market stops quoting.
    minute_utc: int
    # Distinct days the close was observed on.
    days_seen: int
    # Median minutes until the market was seen quoting again, or None when the
    # reopen was never observed. An upper bound, not a schedule: a market that
    # stopped quoting is only streamed again from the next watched-list refresh,
    # so a 45-minute halt reads as 75. Good enough to tell an intraday pause from
    # the end of the day (:attr:`is_pause`), not to announce a reopen time.
    pause_minutes: int | None = None

    @property
    def is_pause(self) -> bool:
        """True when the market comes back the same day (an intraday halt)."""
        return (
            self.pause_minutes is not None and self.pause_minutes <= MAX_PAUSE_MINUTES
        )

    def on(self, day: datetime) -> datetime:
        """This close on the UTC calendar day of ``day``."""
        midnight = day.astimezone(UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return midnight + timedelta(minutes=self.minute_utc)


@dataclass(frozen=True, slots=True)
class CloseStatus:
    """Where a market stands against its learned closes, at one instant."""

    # The next close still ahead (UTC) and the learned close behind it.
    next_close: datetime
    session: SessionClose
    # Set when the market has not quoted since its last close: it is closed now.
    closed_since: datetime | None = None

    @property
    def is_closed(self) -> bool:
        """True when the market has not quoted since its last learned close."""
        return self.closed_since is not None


def to_minute(moment: datetime) -> int:
    """Minutes since the Unix epoch, a naive ``moment`` being read as UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp()) // 60


def _median(values: list[int]) -> int | None:
    """Upper median of ``values``, or None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _has_candle(series: list[int], start: int, end: int) -> bool:
    """True when ``series`` (sorted) holds a minute in ``[start, end)``."""
    index = bisect_left(series, start)
    return index < len(series) and series[index] < end


def _count_candles(series: list[int], start: int, end: int) -> int:
    """Number of minutes of ``series`` (sorted) in ``[start, end)``."""
    return bisect_left(series, end) - bisect_left(series, start)


def learn_session_closes(
    minutes_by_epic: Mapping[str, Iterable[int]],
) -> dict[str, tuple[SessionClose, ...]]:
    """Learn the recurring daily closes of every epic from its candle minutes.

    ``minutes_by_epic`` maps an epic to the epoch minutes (see :func:`to_minute`)
    of its stored 1-minute candles, in any order. Returns, per epic that has at
    least one trusted close, its closes sorted by time of day. An epic that
    trades around the clock, or was not observed long enough, is simply absent.
    """
    series = {epic: sorted(set(minutes)) for epic, minutes in minutes_by_epic.items()}
    series = {epic: minutes for epic, minutes in series.items() if minutes}

    # Stream-wide activity: candles per minute across all epics (is the collector
    # alive?) and epics (re)joining per minute (is the watched list changing?).
    activity: Counter[int] = Counter()
    joins: Counter[int] = Counter()
    for minutes in series.values():
        previous: int | None = None
        for minute in minutes:
            activity[minute] += 1
            if previous is None or minute - previous >= GAP_MINUTES:
                joins[minute] += 1
            previous = minute
    active_minutes = sorted(activity)
    cumulative = [0]
    for minute in active_minutes:
        cumulative.append(cumulative[-1] + activity[minute])

    def candles_between(start: int, end: int) -> int:
        """Candles of all epics in ``[start, end)``."""
        return (
            cumulative[bisect_left(active_minutes, end)]
            - cumulative[bisect_left(active_minutes, start)]
        )

    def joins_between(start: int, end: int) -> int:
        """Epics that started (or resumed) quoting in ``[start, end)``."""
        return sum(joins.get(minute, 0) for minute in range(start, end))

    learned: dict[str, tuple[SessionClose, ...]] = {}
    for epic, minutes in series.items():
        # minute of day -> {day index: observed}, and the pauses seen behind it.
        close_days: dict[int, set[int]] = {}
        pauses: dict[int, list[int]] = {}
        for last, resumed in zip(minutes, [*minutes[1:], None], strict=True):
            if resumed is not None and resumed - last < GAP_MINUTES:
                continue
            after = last + 1
            others = candles_between(after, after + GAP_MINUTES) - _count_candles(
                minutes, after, after + GAP_MINUTES
            )
            if others < ALIVE_CANDLES:
                continue  # the collector stopped too: an outage, not a close
            if joins_between(last - 2, last + ROUND_MINUTES + 1) >= SWAP_JOINS:
                continue  # watched-list swap: others join as this one leaves
            closed_at = -(-last // ROUND_MINUTES) * ROUND_MINUTES
            minute_of_day = closed_at % MINUTES_PER_DAY
            close_days.setdefault(minute_of_day, set()).add(
                closed_at // MINUTES_PER_DAY
            )
            if (
                resumed is not None
                and candles_between(resumed - GAP_MINUTES, resumed) >= ALIVE_CANDLES
            ):
                pauses.setdefault(minute_of_day, []).append(resumed - closed_at)

        traded_days = {minute // MINUTES_PER_DAY for minute in minutes}
        closes: list[SessionClose] = []
        for minute_of_day, days in close_days.items():
            if len(days) < MIN_CLOSE_DAYS:
                continue
            # Days the market traded straight through that minute: evidence
            # against a close there (a one-off halt, or an outdated schedule).
            through = {
                day
                for day in traded_days - days
                if _has_candle(
                    minutes,
                    day * MINUTES_PER_DAY + minute_of_day - GAP_MINUTES,
                    day * MINUTES_PER_DAY + minute_of_day,
                )
                and _has_candle(
                    minutes,
                    day * MINUTES_PER_DAY + minute_of_day + 1,
                    day * MINUTES_PER_DAY + minute_of_day + 1 + GAP_MINUTES,
                )
            }
            recent = sorted(days | through)[-RECENT_DAYS:]
            closed_recent = sum(1 for day in recent if day in days)
            if (
                closed_recent < MIN_CLOSE_DAYS
                or closed_recent / len(recent) < MIN_CLOSE_SHARE
            ):
                continue
            closes.append(
                SessionClose(
                    minute_utc=minute_of_day,
                    days_seen=len(days),
                    pause_minutes=_median(pauses.get(minute_of_day, [])),
                )
            )
        if closes:
            learned[epic] = tuple(sorted(closes, key=lambda c: c.minute_utc))
    return learned


class SessionHours:
    """In-memory holder of the learned closes, read by the dashboard.

    Filled by the scheduler (:meth:`update`) at startup and once a day; empty
    until then, in which case every lookup answers "unknown".
    """

    def __init__(self) -> None:
        self._closes: dict[str, tuple[SessionClose, ...]] = {}
        self.learned_at: datetime | None = None

    def update(self, closes: Mapping[str, tuple[SessionClose, ...]]) -> None:
        """Replace the learned closes with a fresh result."""
        self._closes = dict(closes)
        self.learned_at = datetime.now(UTC)

    def __len__(self) -> int:
        return len(self._closes)

    def closes(self, epic: str) -> tuple[SessionClose, ...]:
        """The learned closes of ``epic``, by time of day (empty when unknown)."""
        return self._closes.get(epic, ())

    def status(
        self,
        epic: str,
        *,
        now: datetime | None = None,
        last_quote: datetime | None = None,
    ) -> CloseStatus | None:
        """The next close of ``epic`` and whether it is closed right now.

        ``last_quote`` is the timestamp of the epic's latest candle; when it is
        not newer than the most recent learned close, the market has not quoted
        since and is reported closed. Without it only the next close is given.
        Returns None when no close was learned for the epic. Saturdays and
        Sundays are skipped: no daily close happens on them.
        """
        closes = self.closes(epic)
        if not closes:
            return None
        now = (now or datetime.now(UTC)).astimezone(UTC)

        upcoming: tuple[datetime, SessionClose] | None = None
        latest: datetime | None = None
        for offset in range(-4, 5):
            day = now + timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            for close in closes:
                moment = close.on(day)
                if moment > now:
                    if upcoming is None or moment < upcoming[0]:
                        upcoming = (moment, close)
                elif latest is None or moment > latest:
                    latest = moment
        if upcoming is None:  # pragma: no cover - a weekday is always ahead
            return None

        closed_since: datetime | None = None
        if last_quote is not None and latest is not None:
            if last_quote.tzinfo is None:
                last_quote = last_quote.replace(tzinfo=UTC)
            if last_quote <= latest:
                closed_since = latest
        return CloseStatus(
            next_close=upcoming[0], session=upcoming[1], closed_since=closed_since
        )
