"""Tests for the trading hours IG publishes (config/market_hours.json)."""

from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.markets.market_hours import MarketHours, find_divergences

_PARIS = ZoneInfo("Europe/Paris")
_REFERENCE_FILE = Path(__file__).resolve().parents[1] / "config/market_hours.json"


def _paris(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    """An instant given on the Paris wall clock."""
    return datetime(year, month, day, hour, minute, tzinfo=_PARIS).astimezone(UTC)


def _clock(moment: datetime | None) -> str | None:
    """Weekday + Paris ``HH:MM`` of a UTC instant, for readable assertions."""
    return moment.astimezone(_PARIS).strftime("%a %H:%M") if moment else None


def _hours(epics: dict, **extra) -> MarketHours:
    """A reference table read on 2026-10-12 (Paris on summer time)."""
    return MarketHours.from_dict(
        {
            "as_of": "2026-10-12",
            "timezone": "Europe/Paris",
            "sources": {"page": "https://example.test/hours"},
            "epics": epics,
            **extra,
        }
    )


def _daily(*sessions: tuple[str, str], follows: str = "Europe/Paris") -> dict:
    return {
        "label": "row",
        "source": "page",
        "follows": follows,
        "sessions": [{"open": o, "close": c} for o, c in sessions],
    }


class TestSchedule:
    def test_open_market_gives_its_close_and_next_open(self):
        hours = _hours({"COCOA": _daily(("10:45", "19:30"))})

        status = hours.schedule("COCOA").status(_paris(2026, 12, 1, 12))

        assert status.is_open
        assert _clock(status.closes_at) == "Tue 19:30"
        assert _clock(status.opens_at) == "Wed 10:45"

    def test_closed_market_gives_when_it_opens(self):
        hours = _hours({"COCOA": _daily(("10:45", "19:30"))})

        before = hours.schedule("COCOA").status(_paris(2026, 12, 1, 9))
        after = hours.schedule("COCOA").status(_paris(2026, 12, 1, 20))

        assert not before.is_open and before.closes_at is None
        assert _clock(before.opens_at) == "Tue 10:45"
        assert _clock(after.opens_at) == "Wed 10:45"

    def test_the_close_minute_itself_is_closed(self):
        hours = _hours({"COCOA": _daily(("10:45", "19:30"))})

        assert not hours.schedule("COCOA").status(_paris(2026, 12, 1, 19, 30)).is_open
        assert hours.schedule("COCOA").status(_paris(2026, 12, 1, 19, 29)).is_open

    def test_an_intraday_pause_is_a_close_followed_by_a_reopen(self):
        hours = _hours({"WHEAT": _daily(("02:00", "14:45"), ("15:30", "20:20"))})
        schedule = hours.schedule("WHEAT")

        morning = schedule.status(_paris(2026, 12, 1, 12))
        halted = schedule.status(_paris(2026, 12, 1, 15))
        afternoon = schedule.status(_paris(2026, 12, 1, 16))

        assert _clock(morning.closes_at) == "Tue 14:45"
        assert morning.pause_minutes == 45
        assert not halted.is_open and _clock(halted.opens_at) == "Tue 15:30"
        assert _clock(afternoon.closes_at) == "Tue 20:20"
        assert afternoon.pause_minutes == 340

    def test_friday_close_reopens_after_the_weekend(self):
        hours = _hours({"COCOA": _daily(("10:45", "19:30"))})

        friday = hours.schedule("COCOA").status(_paris(2026, 12, 4, 12))
        saturday = hours.schedule("COCOA").status(_paris(2026, 12, 5, 12))

        assert _clock(friday.opens_at) == "Mon 10:45"
        assert not saturday.is_open and _clock(saturday.opens_at) == "Mon 10:45"

    def test_a_weekly_window_only_closes_at_the_end_of_the_week(self):
        hours = _hours(
            {
                "EURUSD": {
                    "label": "forex",
                    "sessions": [{"from": "sun 22:00", "to": "fri 22:59"}],
                }
            }
        )
        schedule = hours.schedule("EURUSD")

        tuesday = schedule.status(_paris(2026, 12, 1, 12))
        saturday = schedule.status(_paris(2026, 12, 5, 12))
        sunday_night = schedule.status(_paris(2026, 12, 6, 22, 30))

        assert tuesday.is_open and _clock(tuesday.closes_at) == "Fri 22:59"
        assert _clock(tuesday.opens_at) == "Sun 22:00"
        assert not saturday.is_open and _clock(saturday.opens_at) == "Sun 22:00"
        assert sunday_night.is_open and _clock(sunday_night.closes_at) == "Fri 22:59"

    def test_sessions_that_touch_are_one_session(self):
        # 02:00-24:00 then 00:00-23:00 the next day: no close at midnight.
        hours = _hours(
            {
                "X": {
                    "label": "x",
                    "sessions": [
                        {"days": "mon", "open": "02:00", "close": "24:00"},
                        {"days": "tue", "open": "00:00", "close": "23:00"},
                    ],
                }
            }
        )

        status = hours.schedule("X").status(_paris(2026, 11, 30, 12))  # a Monday

        assert _clock(status.closes_at) == "Tue 23:00"

    def test_a_session_running_past_midnight(self):
        hours = _hours({"NIGHT": _daily(("22:00", "04:00"))})

        status = hours.schedule("NIGHT").status(_paris(2026, 12, 1, 23))

        assert status.is_open and _clock(status.closes_at) == "Wed 04:00"

    def test_a_market_open_all_week_never_closes(self):
        hours = _hours(
            {
                "ALWAYS": {
                    "label": "always",
                    "sessions": [
                        {"days": "mon-sun", "open": "00:00", "close": "24:00"}
                    ],
                }
            }
        )

        status = hours.schedule("ALWAYS").status(_paris(2026, 12, 1, 12))

        assert status.is_open and status.closes_at is None and status.opens_at is None
        assert hours.schedule("ALWAYS").closes_on(date(2026, 12, 1)) == []


class TestFollowsTheMarketsOwnClock:
    """IG prints Paris hours; a US market keeps New York time all year."""

    def _cocoa(self) -> MarketHours:
        return _hours({"COCOA": _daily(("10:45", "19:30"), follows="America/New_York")})

    def test_same_paris_hours_when_both_zones_agree(self):
        winter = self._cocoa().schedule("COCOA").status(_paris(2026, 12, 1, 12))
        summer = self._cocoa().schedule("COCOA").status(_paris(2027, 7, 6, 12))

        assert _clock(winter.closes_at) == "Tue 19:30"
        assert _clock(summer.closes_at) == "Tue 19:30"

    def test_one_hour_earlier_in_paris_while_only_the_us_is_on_summer_time(self):
        # 14-28 March 2027: New York has changed clocks, Paris not yet.
        status = self._cocoa().schedule("COCOA").status(_paris(2027, 3, 16, 12))

        assert _clock(status.closes_at) == "Tue 18:30"

    def test_a_market_following_paris_never_moves(self):
        hours = _hours({"MATIF": _daily(("10:45", "18:30"))})

        status = hours.schedule("MATIF").status(_paris(2027, 3, 16, 12))

        assert _clock(status.closes_at) == "Tue 18:30"


class TestLookup:
    def _table(self) -> MarketHours:
        return _hours(
            {
                "CS.D.USDINR.CFD.IP": "emfx",
                "CS.D.BITCOIN.CEF.IP": _daily(("09:00", "23:00")),
            },
            profiles={
                "forex": {
                    "label": "forex",
                    "sessions": [{"from": "sun 22:00", "to": "fri 22:59"}],
                },
                "emfx": {
                    "label": "emfx",
                    "sessions": [{"open": "02:30", "close": "22:00"}],
                },
            },
            fiat_pair_profile="forex",
            fiat_currencies=["EUR", "USD", "INR", "JPY"],
        )

    def test_an_epic_can_name_a_profile(self):
        assert self._table().schedule("CS.D.USDINR.CFD.IP").label == "emfx"

    def test_an_unlisted_fiat_pair_takes_the_forex_profile(self):
        table = self._table()

        assert table.schedule("CS.D.EURUSD.CEF.IP").label == "forex"
        assert table.schedule("CS.D.USDJPY.CFD.IP").label == "forex"

    def test_a_non_fiat_pair_is_not_mistaken_for_forex(self):
        table = self._table()

        # Six letters, but ETH is not a fiat currency.
        assert table.schedule("CS.D.ETHUSD.CFD.IP") is None
        assert table.schedule("IX.D.EURUSD.CFD.IP") is None
        assert table.schedule("CS.D.CFEGOLD.CFE.IP") is None

    def test_an_empty_table_knows_nothing(self):
        assert MarketHours().schedule("CS.D.EURUSD.CEF.IP") is None
        assert len(MarketHours()) == 0


class TestMalformedFile:
    @pytest.mark.parametrize(
        "entry",
        [
            "missing_profile",
            {"label": "x", "sessions": []},
            {"label": "x", "sessions": [{"open": "25:00", "close": "26:00"}]},
            {"label": "x", "sessions": [{"open": "10:00", "close": "banana"}]},
            {
                "label": "x",
                "sessions": [{"days": "fri-mon", "open": "1:00", "close": "2:00"}],
            },
            {"label": "x", "sessions": [{"from": "someday 10:00", "to": "fri 22:00"}]},
            {
                "label": "x",
                "follows": "Mars/Olympus",
                "sessions": [{"open": "1:00", "close": "2:00"}],
            },
        ],
    )
    def test_a_bad_entry_fails_the_whole_load(self, entry):
        with pytest.raises(ValueError, match="market hours"):
            _hours({"BAD": entry})

    def test_missing_as_of_is_rejected(self):
        with pytest.raises(ValueError, match="as_of"):
            MarketHours.from_dict({"epics": {}})

    def test_unreadable_file_is_a_value_error(self, tmp_path):
        with pytest.raises(ValueError, match="cannot read"):
            MarketHours.load(tmp_path / "absent.json")
        broken = tmp_path / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError, match="cannot read"):
            MarketHours.load(broken)


class TestDivergences:
    def _table(self) -> MarketHours:
        return _hours({"COCOA": _daily(("10:45", "19:30"))})

    def test_a_learned_close_matching_the_published_one_is_fine(self):
        # 19:30 Paris in winter is 18:30 UTC; candles stopping at 18:25 UTC agree.
        now = _paris(2026, 12, 1, 12)

        assert find_divergences(self._table(), {"COCOA": [18 * 60 + 30]}, now) == []
        assert find_divergences(self._table(), {"COCOA": [18 * 60 + 25]}, now) == []

    def test_a_learned_close_the_page_does_not_explain_is_reported(self):
        now = _paris(2026, 12, 1, 12)

        lines = find_divergences(self._table(), {"COCOA": [22 * 60]}, now)

        assert len(lines) == 1
        assert "COCOA" in lines[0] and "22:00 UTC" in lines[0]

    def test_an_epic_without_published_hours_is_ignored(self):
        now = _paris(2026, 12, 1, 12)

        assert find_divergences(self._table(), {"UNLISTED": [600]}, now) == []


class TestShippedReferenceFile:
    """The transcript of IG's pages that ships with the project must load."""

    @pytest.fixture(scope="class")
    def hours(self) -> MarketHours:
        return MarketHours.load(_REFERENCE_FILE)

    def test_it_loads_and_is_dated(self, hours):
        assert hours.as_of == date(2026, 10, 12)
        assert len(hours) > 50

    @pytest.mark.parametrize(
        ("epic", "closes", "reopens"),
        [
            # IG: "Cacao (US) New York 10h45-19h30"
            ("CC.D.CC.UNC.IP", "Tue 19:30", "Wed 10:45"),
            # IG: "Blé (Chicago) 02h00-14h45 / 15h30-20h20"
            ("CC.D.W.UNC.IP", "Tue 14:45", "Tue 15:30"),
            # IG: "Or — 24 heures excepté 23h00-00h00"
            ("MT.D.GC.FWS2.IP", "Tue 23:00", "Wed 00:00"),
            # IG: "Pétrole - Brut Brent 02h00-00h00"
            ("CC.D.LCO.UNC.IP", "Wed 00:00", "Wed 02:00"),
            # IG forex: "22h00 le dimanche jusqu'à 22h59 le vendredi"
            ("CS.D.EURUSD.CEF.IP", "Fri 22:59", "Sun 22:00"),
            ("CS.D.GBPZAR.CFD.IP", "Fri 22:59", "Sun 22:00"),
            # IG: "EMFX USD/PHP 02.30-22.00"
            ("CS.D.USDPHP.CFD.IP", "Tue 22:00", "Wed 02:30"),
            # IG: crypto "de 9h le samedi jusqu'à 23h le vendredi"
            ("CS.D.BITCOIN.CEF.IP", "Fri 23:00", "Sat 09:00"),
            # IG: 24-hour index, "00h02 ... 23h00 (CET) le vendredi"
            ("IX.D.DAX.IFMM.IP", "Fri 23:00", "Mon 00:02"),
        ],
    )
    def test_known_rows_on_a_winter_tuesday_noon(self, hours, epic, closes, reopens):
        status = hours.schedule(epic).status(_paris(2026, 12, 1, 12))

        assert status.is_open
        assert _clock(status.closes_at) == closes
        assert _clock(status.opens_at) == reopens

    def test_brent_closes_an_hour_earlier_on_friday(self, hours):
        status = hours.schedule("CC.D.LCO.UNC.IP").status(_paris(2026, 12, 4, 12))

        assert _clock(status.closes_at) == "Fri 23:00"
        assert _clock(status.opens_at) == "Mon 02:00"

    def test_markets_the_pages_do_not_settle_are_left_out(self, hours):
        # UK natural gas: the page says 17h59 but candles run to 23:00 (stale
        # page); "Cuivre" spot: ambiguous between two rows. Both stay unlisted
        # rather than guessed.
        assert hours.schedule("EN.D.ICENG.FWS1.IP") is None
        assert hours.schedule("CS.D.COPPER.CFD.IP") is None
