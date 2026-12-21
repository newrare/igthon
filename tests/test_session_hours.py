"""Tests for the market closes learned from the candle history."""

from datetime import UTC, datetime, timedelta

from src.markets.session_hours import (
    MINUTES_PER_DAY,
    SessionClose,
    SessionHours,
    learn_session_closes,
    to_minute,
)

# A Monday, so five consecutive days are five trading days.
_MONDAY = datetime(2026, 11, 2, tzinfo=UTC)
_DAY0 = to_minute(_MONDAY) // MINUTES_PER_DAY


def _span(day: int, start: str, end: str) -> list[int]:
    """Epoch minutes of one candle per minute from ``start`` to ``end`` included."""

    def minute(clock: str) -> int:
        hour, mins = clock.split(":")
        return (_DAY0 + day) * MINUTES_PER_DAY + int(hour) * 60 + int(mins)

    return list(range(minute(start), minute(end) + 1))


def _background(days: range, start: str = "06:00", end: str = "23:00") -> dict:
    """Three markets quoting all day long: proof that the collector is alive."""
    minutes = [m for day in days for m in _span(day, start, end)]
    return {f"BG.{i}": list(minutes) for i in range(3)}


def _minute_of_day(clock: str) -> int:
    hour, mins = clock.split(":")
    return int(hour) * 60 + int(mins)


class TestLearnSessionCloses:
    def test_a_close_seen_every_day_is_learned(self):
        days = range(5)
        data = _background(days)
        data["COCOA"] = [m for d in days for m in _span(d, "10:00", "18:29")]

        closes = learn_session_closes(data)

        (close,) = closes["COCOA"]
        assert close.minute_utc == _minute_of_day("18:30")
        assert close.days_seen == 5
        # Back at 10:00 the next morning: the end of its day, not a pause.
        assert close.pause_minutes == 15 * 60 + 30
        assert not close.is_pause
        # The markets that never stop are simply absent.
        assert "BG.0" not in closes

    def test_a_collector_outage_is_not_a_close(self):
        # Every market stops at the same minute: the bot went down.
        days = range(5)
        data = _background(days, end="18:29")
        data["COCOA"] = [m for d in days for m in _span(d, "10:00", "18:29")]

        assert learn_session_closes(data) == {}

    def test_a_watched_list_swap_is_not_a_close(self):
        # The epic leaves the stream exactly when three others join it.
        days = range(5)
        data = _background(days)
        data["DROPPED"] = [m for d in days for m in _span(d, "08:00", "11:59")]
        for i in range(3):
            data[f"JOINED.{i}"] = [m for d in days for m in _span(d, "12:00", "16:00")]

        closes = learn_session_closes(data)

        assert "DROPPED" not in closes

    def test_two_days_are_not_enough(self):
        days = range(2)
        data = _background(days)
        data["COCOA"] = [m for d in days for m in _span(d, "10:00", "18:29")]

        assert learn_session_closes(data) == {}

    def test_a_close_outvoted_by_recent_open_days_is_dropped(self):
        # Three closes at 18:30, then the market trades through that minute for
        # six days (a schedule that moved): the old time no longer holds.
        days = range(9)
        data = _background(days)
        data["SHIFTED"] = [m for d in range(3) for m in _span(d, "10:00", "18:29")]
        data["SHIFTED"] += [m for d in range(3, 9) for m in _span(d, "10:00", "19:29")]

        closes = learn_session_closes(data)

        assert [c.minute_utc for c in closes["SHIFTED"]] == [_minute_of_day("19:30")]

    def test_the_close_is_rounded_up_to_the_grid(self):
        days = range(4)
        data = _background(days)
        # A thin market: the last candle comes a few minutes before the close.
        data["THIN"] = [m for d in days for m in _span(d, "10:00", "18:26")]
        # A closing tick stamped on the close minute itself stays there.
        data["TICK"] = [m for d in days for m in _span(d, "10:00", "17:30")]

        closes = learn_session_closes(data)

        assert closes["THIN"][0].minute_utc == _minute_of_day("18:30")
        assert closes["TICK"][0].minute_utc == _minute_of_day("17:30")

    def test_an_intraday_pause_and_the_end_of_day_are_both_learned(self):
        days = range(5)
        data = _background(days)
        data["WHEAT"] = [
            m
            for d in days
            for m in _span(d, "08:00", "13:44") + _span(d, "14:30", "19:19")
        ]

        pause, end_of_day = learn_session_closes(data)["WHEAT"]

        assert pause.minute_utc == _minute_of_day("13:45")
        assert pause.pause_minutes == 45
        assert pause.is_pause
        assert end_of_day.minute_utc == _minute_of_day("19:20")
        # Back the next morning only: that one is the end of the day.
        assert not end_of_day.is_pause

    def test_empty_history_learns_nothing(self):
        assert learn_session_closes({}) == {}
        assert learn_session_closes({"EMPTY": []}) == {}


class TestSessionHoursStatus:
    def _hours(self) -> SessionHours:
        hours = SessionHours()
        hours.update(
            {
                "COCOA": (SessionClose(_minute_of_day("18:30"), 5),),
                "WHEAT": (
                    SessionClose(_minute_of_day("13:45"), 5, pause_minutes=45),
                    SessionClose(_minute_of_day("19:20"), 5),
                ),
            }
        )
        return hours

    def test_unknown_epic_has_no_status(self):
        assert self._hours().status("FOREX", now=_MONDAY) is None
        assert SessionHours().status("COCOA", now=_MONDAY) is None

    def test_next_close_is_today_while_it_is_still_ahead(self):
        now = _MONDAY + timedelta(hours=17)

        status = self._hours().status("COCOA", now=now)

        assert status.next_close == _MONDAY + timedelta(hours=18, minutes=30)
        assert not status.is_closed

    def test_the_nearest_of_several_closes_is_given(self):
        hours = self._hours()

        morning = hours.status("WHEAT", now=_MONDAY + timedelta(hours=9))
        afternoon = hours.status("WHEAT", now=_MONDAY + timedelta(hours=15))

        assert morning.next_close == _MONDAY + timedelta(hours=13, minutes=45)
        assert morning.session.is_pause
        assert afternoon.next_close == _MONDAY + timedelta(hours=19, minutes=20)
        assert not afternoon.session.is_pause

    def test_past_todays_close_the_next_one_is_tomorrow(self):
        now = _MONDAY + timedelta(hours=20)

        status = self._hours().status("COCOA", now=now)

        assert status.next_close == _MONDAY + timedelta(days=1, hours=18, minutes=30)

    def test_the_weekend_is_skipped(self):
        friday_evening = _MONDAY + timedelta(days=4, hours=20)

        status = self._hours().status("COCOA", now=friday_evening)

        assert status.next_close == _MONDAY + timedelta(days=7, hours=18, minutes=30)

    def test_no_quote_since_the_close_means_closed(self):
        now = _MONDAY + timedelta(hours=20)
        last_quote = _MONDAY + timedelta(hours=18, minutes=29)

        status = self._hours().status("COCOA", now=now, last_quote=last_quote)

        assert status.closed_since == _MONDAY + timedelta(hours=18, minutes=30)
        assert status.is_closed

    def test_a_quote_after_the_close_means_open_again(self):
        now = _MONDAY + timedelta(days=1, hours=11)
        # Naive timestamps are read as UTC (how the candle table stores them).
        last_quote = (now - timedelta(minutes=1)).replace(tzinfo=None)

        status = self._hours().status("COCOA", now=now, last_quote=last_quote)

        assert not status.is_closed
        assert status.next_close == _MONDAY + timedelta(days=1, hours=18, minutes=30)


def test_to_minute_reads_a_naive_datetime_as_utc():
    aware = datetime(2026, 11, 2, 18, 29, tzinfo=UTC)

    assert to_minute(aware) == to_minute(aware.replace(tzinfo=None))
    assert to_minute(aware) % MINUTES_PER_DAY == 18 * 60 + 29
