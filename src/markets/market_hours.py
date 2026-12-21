"""Market hours — the trading hours IG publishes, per epic.

IG's API exposes no schedule (``instrument.openingHours`` is ``null`` on every
version of ``/markets/{epic}``), but its public help pages print the trading
hours of each market. ``config/market_hours.json`` is a hand-copied transcript
of those tables, keyed by epic; this module turns it into a weekly schedule that
answers, at any instant: is the market open, when does it close, when does it
open again.

Two things the file carries on top of the raw hours:

* **profiles** — hours shared by many markets (forex, crypto, "24 hours except
  23:00-00:00"…), written once. An epic maps to a profile name or to an entry of
  its own. A fiat currency pair with no entry takes the forex profile, so a pair
  the scanner discovers tomorrow is covered without touching the file.
* **follows** — the time zone the market really keeps. IG prints every hour on
  the Paris clock *of the day the page was read* (``as_of``); a market run from
  New York moves by an hour on the Paris clock during the weeks the two zones
  disagree on daylight saving. The hours are therefore re-expressed once in the
  zone the market follows, and read back on today's clock from there.

What it does **not** know: holidays, early closes and any change IG has not yet
put on its pages. The closes learned from the candle history
(:mod:`src.markets.session_hours`) are kept next to it for the markets the file
does not list, and to flag an entry the candles contradict
(:func:`find_divergences`).

Informative only, like the learned closes: it feeds the dashboard and never
closes or blocks a trade. Pure apart from :meth:`MarketHours.load`, which reads
the one local file.
"""

import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

MINUTES_PER_DAY = 1440
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# A learned close further than this from every published close is a divergence.
DIVERGENCE_TOLERANCE_MINUTES = 10


@dataclass(frozen=True, slots=True)
class HoursStatus:
    """Where a market stands in its published week, at one instant (UTC)."""

    is_open: bool
    # End of the session in progress; None while the market is closed.
    closes_at: datetime | None
    # Start of the next session: after ``closes_at`` when open, else from now.
    opens_at: datetime | None

    @property
    def pause_minutes(self) -> int | None:
        """Minutes between the coming close and the reopen, when both are known."""
        if self.closes_at is None or self.opens_at is None:
            return None
        return int((self.opens_at - self.closes_at).total_seconds() // 60)


def _parse_clock(value: object) -> int:
    """Parse ``HH:MM`` (``24:00`` allowed) to minutes of the day."""
    if not isinstance(value, str):
        raise ValueError(f"expected HH:MM, got {value!r}")
    hours, _, minutes = value.strip().partition(":")
    try:
        total = int(hours) * 60 + int(minutes)
    except ValueError as exc:
        raise ValueError(f"expected HH:MM, got {value!r}") from exc
    if not (0 <= total <= MINUTES_PER_DAY and 0 <= int(minutes) < 60):
        raise ValueError(f"time out of range: {value!r}")
    return total


def _parse_weekday(value: str) -> int:
    try:
        return _WEEKDAYS.index(value.strip().lower())
    except ValueError as exc:
        raise ValueError(f"unknown weekday {value!r}") from exc


def _parse_days(value: object) -> list[int]:
    """Parse ``"mon-fri"``, ``"fri"`` or ``"mon,wed"`` to weekday indexes."""
    if not isinstance(value, str):
        raise ValueError(f"expected a day range, got {value!r}")
    days: list[int] = []
    for part in value.split(","):
        first, dash, last = part.partition("-")
        start = _parse_weekday(first)
        end = _parse_weekday(last) if dash else start
        if end < start:
            raise ValueError(f"day range goes backwards: {part!r}")
        days.extend(range(start, end + 1))
    return days


def _parse_moment(value: object) -> int:
    """Parse ``"sun 22:00"`` to minutes of the week (Monday 00:00 = 0)."""
    if not isinstance(value, str) or " " not in value.strip():
        raise ValueError(f"expected '<day> HH:MM', got {value!r}")
    day, clock = value.strip().split(None, 1)
    return _parse_weekday(day) * MINUTES_PER_DAY + _parse_clock(clock)


def _parse_sessions(sessions: object) -> list[tuple[int, int]]:
    """Turn the file's session entries into ``(start, end)`` minutes of the week.

    Two shapes: ``{"days": "mon-fri", "open": "10:45", "close": "19:30"}`` (the
    same hours on each listed day; a close at or before the open runs past
    midnight) and ``{"from": "sun 22:00", "to": "fri 22:59"}`` (one continuous
    window). ``end`` may exceed a week: the window then wraps into the next one.
    """
    if not isinstance(sessions, list) or not sessions:
        raise ValueError("no sessions")
    intervals: list[tuple[int, int]] = []
    for entry in sessions:
        if not isinstance(entry, dict):
            raise ValueError(f"session must be an object, got {entry!r}")
        if "from" in entry:
            start, end = _parse_moment(entry["from"]), _parse_moment(entry.get("to"))
            if end <= start:
                end += MINUTES_PER_WEEK
            intervals.append((start, end))
            continue
        opens, closes = _parse_clock(entry.get("open")), _parse_clock(
            entry.get("close")
        )
        if closes <= opens:
            closes += MINUTES_PER_DAY
        for day in _parse_days(entry.get("days", "mon-fri")):
            intervals.append(
                (day * MINUTES_PER_DAY + opens, day * MINUTES_PER_DAY + closes)
            )
    return intervals


def _merge(intervals: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    """Sort, and join sessions that touch or overlap (also across the week end).

    Two sessions with no gap between them are one for whoever holds a position:
    there is no close to announce at their boundary.
    """
    ordered = sorted(
        (start % MINUTES_PER_WEEK, start % MINUTES_PER_WEEK + (end - start))
        for start, end in intervals
    )
    merged: list[list[int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    # The last session may run into the first one of the following week.
    while len(merged) > 1 and merged[-1][1] >= merged[0][0] + MINUTES_PER_WEEK:
        first = merged.pop(0)
        merged[-1][1] = max(merged[-1][1], first[1] + MINUTES_PER_WEEK)
    if merged and merged[0][1] - merged[0][0] >= MINUTES_PER_WEEK:
        return ((0, MINUTES_PER_WEEK),)  # never closes
    return tuple((start, end) for start, end in merged)


@dataclass(frozen=True, slots=True)
class MarketSchedule:
    """The published week of one market, in the zone the market follows."""

    # The row as IG prints it (market name and hours on the Paris clock).
    label: str
    # Page the row was copied from.
    source_url: str
    follows: ZoneInfo
    # Sessions as (start, end) minutes of the week on the ``follows`` clock.
    intervals: tuple[tuple[int, int], ...]

    @property
    def never_closes(self) -> bool:
        """True for a market open all week long (no close at all)."""
        return self.intervals == ((0, MINUTES_PER_WEEK),)

    def _at(self, week_start: datetime, minute: int) -> datetime:
        """The UTC instant of ``minute`` of the week starting at ``week_start``."""
        local = week_start + timedelta(minutes=minute)
        return local.replace(tzinfo=self.follows).astimezone(UTC)

    def status(self, now: datetime | None = None) -> HoursStatus:
        """Is the market open at ``now``, when does it close, when does it reopen."""
        now = (now or datetime.now(UTC)).astimezone(UTC)
        local = now.astimezone(self.follows)
        # Naive local midnight of the Monday of this week: sessions are laid out
        # on the wall clock, and only converted to UTC once the day is known, so
        # a daylight-saving change inside the week lands on the right side.
        week_start = datetime.combine(
            local.date() - timedelta(days=local.weekday()), time.min
        )
        position = (
            local.weekday() * MINUTES_PER_DAY
            + local.hour * 60
            + local.minute
            + local.second / 60
        )
        if self.never_closes:
            return HoursStatus(is_open=True, closes_at=None, opens_at=None)

        spans = sorted(
            (start + shift, end + shift)
            for start, end in self.intervals
            for shift in (-MINUTES_PER_WEEK, 0, MINUTES_PER_WEEK, 2 * MINUTES_PER_WEEK)
        )
        current = next(
            ((start, end) for start, end in spans if start <= position < end), None
        )
        after = current[1] if current else position
        following = next((start for start, _ in spans if start >= after), None)
        return HoursStatus(
            is_open=current is not None,
            closes_at=self._at(week_start, current[1]) if current else None,
            opens_at=(
                self._at(week_start, following) if following is not None else None
            ),
        )

    def closes_on(self, day: date) -> list[datetime]:
        """Every close (UTC) falling on the local calendar ``day`` of the market."""
        week_start = datetime.combine(day - timedelta(days=day.weekday()), time.min)
        first = day.weekday() * MINUTES_PER_DAY
        closes: list[datetime] = []
        if self.never_closes:
            return closes
        for _, end in self.intervals:
            for shift in (-MINUTES_PER_WEEK, 0):
                minute = end + shift
                # A session ending at midnight belongs to the day it ran on.
                if first < minute <= first + MINUTES_PER_DAY:
                    closes.append(self._at(week_start, minute))
        return sorted(closes)


@dataclass(slots=True)
class MarketHours:
    """The published hours of every listed market (empty until loaded)."""

    as_of: date | None = None
    _schedules: dict[str, MarketSchedule] = field(default_factory=dict)
    _fiat: frozenset[str] = frozenset()
    _fiat_schedule: MarketSchedule | None = None

    def __len__(self) -> int:
        return len(self._schedules)

    def schedule(self, epic: str) -> MarketSchedule | None:
        """The published week of ``epic``, or None when the file does not cover it."""
        own = self._schedules.get(epic)
        if own is not None:
            return own
        if self._fiat_schedule is not None and self._is_fiat_pair(epic):
            return self._fiat_schedule
        return None

    def _is_fiat_pair(self, epic: str) -> bool:
        """True for ``CS.D.<AAABBB>.…`` where both halves are fiat currencies."""
        parts = epic.split(".")
        if len(parts) < 3 or parts[0] != "CS":
            return False
        pair = parts[2]
        return len(pair) == 6 and pair[:3] in self._fiat and pair[3:] in self._fiat

    @classmethod
    def load(cls, path: str | Path) -> "MarketHours":
        """Read the reference file. Raises ``ValueError`` on a malformed file.

        One bad entry fails the whole load on purpose: a schedule silently
        skipped would show a market as "unknown" and hide the typo.
        """
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read market hours file {path}: {exc}") from exc
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: Mapping) -> "MarketHours":
        """Build the schedules from the parsed reference file."""
        try:
            as_of = date.fromisoformat(raw["as_of"])
            published = ZoneInfo(raw.get("timezone", "Europe/Paris"))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"market hours: bad 'as_of' or 'timezone': {exc}") from exc
        sources: Mapping = raw.get("sources") or {}
        profiles: Mapping = raw.get("profiles") or {}
        # Offsets are read at noon of the day IG's hours were copied.
        reference = datetime.combine(as_of, time(12))

        def build(name: str, entry: object) -> MarketSchedule:
            if not isinstance(entry, dict):
                raise ValueError(f"market hours: {name}: expected an object")
            try:
                follows = ZoneInfo(entry.get("follows") or published.key)
                shift = int(
                    (
                        reference.replace(tzinfo=follows).utcoffset()
                        - reference.replace(tzinfo=published).utcoffset()
                    ).total_seconds()
                    // 60
                )
                intervals = _merge(
                    [
                        (start + shift, end + shift)
                        for start, end in _parse_sessions(entry.get("sessions"))
                    ]
                )
            except (ValueError, KeyError) as exc:
                raise ValueError(f"market hours: {name}: {exc}") from exc
            return MarketSchedule(
                label=str(entry.get("label") or name),
                source_url=str(sources.get(entry.get("source"), "")),
                follows=follows,
                intervals=intervals,
            )

        built_profiles = {name: build(name, entry) for name, entry in profiles.items()}
        schedules: dict[str, MarketSchedule] = {}
        for epic, entry in (raw.get("epics") or {}).items():
            if isinstance(entry, str):
                if entry not in built_profiles:
                    raise ValueError(f"market hours: {epic}: unknown profile {entry!r}")
                schedules[epic] = built_profiles[entry]
            else:
                schedules[epic] = build(epic, entry)

        fiat_profile = raw.get("fiat_pair_profile")
        if fiat_profile is not None and fiat_profile not in built_profiles:
            raise ValueError(f"market hours: unknown fiat profile {fiat_profile!r}")
        return cls(
            as_of=as_of,
            _schedules=schedules,
            _fiat=frozenset(raw.get("fiat_currencies") or ()),
            _fiat_schedule=built_profiles.get(fiat_profile),
        )


def find_divergences(
    hours: MarketHours,
    learned_minutes: Mapping[str, Iterable[int]],
    now: datetime | None = None,
) -> list[str]:
    """Learned closes the published hours do not account for, one line each.

    ``learned_minutes`` maps an epic to the UTC minutes of the day at which its
    candles were seen to stop (:mod:`src.markets.session_hours`). A learned close
    further than :data:`DIVERGENCE_TOLERANCE_MINUTES` from every published close
    of the current week means the page is out of date, the epic is mapped to the
    wrong row, or the market's clocks have just changed — worth a look, never an
    automatic correction.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    monday = now.date() - timedelta(days=now.weekday())
    lines: list[str] = []
    for epic, minutes in sorted(learned_minutes.items()):
        schedule = hours.schedule(epic)
        if schedule is None:
            continue
        published = {
            close.hour * 60 + close.minute
            for offset in range(-1, 8)
            for close in schedule.closes_on(monday + timedelta(days=offset))
        }
        for minute in sorted(minutes):
            gap = min(
                (
                    min(abs(minute - p), MINUTES_PER_DAY - abs(minute - p))
                    for p in published
                ),
                default=None,
            )
            if gap is None or gap > DIVERGENCE_TOLERANCE_MINUTES:
                clock = f"{minute // 60:02d}:{minute % 60:02d}"
                lines.append(
                    f"{epic}: candles stop at {clock} UTC, "
                    f"not a published close ({schedule.label})"
                )
    return lines
