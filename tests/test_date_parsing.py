"""German dates and start times are read in one place, and never guessed.

Months fail closed (issue #28); times, years and invalid dates do too (#147).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from bs4 import BeautifulSoup, Tag

from boringhannover.constants import BERLIN_TZ, EVENT_LOOKAHEAD_DAYS
from boringhannover.date_parsing import (
    UNKNOWN_MONTH_TOKEN,
    Clock,
    EventStart,
    lookup_german_month,
    parse_day,
    parse_event_start,
    parse_iso_start,
    parse_start_time,
    resolve_year,
)
from boringhannover.models import Event
from boringhannover.sources.concerts.bei_chez_heinz import BeiChezHeinzSource
from boringhannover.sources.concerts.zag_arena import ZAGArenaSource


NOW = datetime(2026, 12, 22, 12, 0, tzinfo=BERLIN_TZ)


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("Januar", 1),
        ("Februar", 2),
        ("März", 3),
        ("April", 4),
        ("Mai", 5),
        ("Juni", 6),
        ("Juli", 7),
        ("August", 8),
        ("September", 9),
        ("Oktober", 10),
        ("November", 11),
        ("Dezember", 12),
        ("Jan", 1),
        ("Feb", 2),
        ("Mär", 3),
        ("Mrz", 3),
        ("Mar", 3),
        ("Apr", 4),
        ("Jun", 6),
        ("Jul", 7),
        ("Aug", 8),
        ("SEP", 9),
        ("Sept", 9),
        ("OKT", 10),
        ("Oct", 10),
        ("Nov", 11),
        ("Dez", 12),
        ("Dec", 12),
    ],
)
def test_lookup_german_month_recognises_supported_tokens(
    token: str, expected: int
) -> None:
    assert lookup_german_month(token) == expected


@pytest.mark.parametrize("token", ["", "   ", "Foo", "Septembre", "Settembre"])
def test_lookup_german_month_rejects_unknown_tokens_without_logging(
    token: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Logging is the caller's job; the lookup stays pure.
    with caplog.at_level(logging.WARNING, logger="boringhannover.date_parsing"):
        assert lookup_german_month(token) is None

    assert caplog.records == []


def test_an_unknown_month_is_rejected_with_a_full_diagnostic(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_value = "AB22XXX2025"

    with caplog.at_level(logging.WARNING, logger="boringhannover.date_parsing"):
        result = parse_day(raw_value, source_key="capitol_hannover")

    assert result is None
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.date_parse_failure == {
        "code": UNKNOWN_MONTH_TOKEN,
        "sourceKey": "capitol_hannover",
        "field": "start",
        "rawValue": raw_value,
        "normalizedToken": "xxx",
    }
    assert raw_value in record.getMessage()


def _zag_item(day: str, month: str) -> Tag:
    item = BeautifulSoup(
        '<div class="wpem-event-layout-wrapper">'
        '<div class="wpem-heading-text">Mystery Show</div>'
        f'<span class="wpem-date">{day}</span>'
        f'<span class="wpem-month">{month}</span>'
        '<a class="wpem-event-action-url" href="/event/mystery">Tickets</a>'
        "</div>",
        "html.parser",
    ).select_one(".wpem-event-layout-wrapper")
    assert item is not None
    return item


def test_zag_arena_reads_the_calendar_leaf_without_a_date_line() -> None:
    start = ZAGArenaSource()._parse_start(_zag_item("22", "Sep."), NOW)

    assert start == EventStart(date(2027, 9, 22))


@pytest.mark.parametrize(
    ("parse", "raw_value"),
    [
        (
            lambda: ZAGArenaSource()._parse_start(_zag_item("22", "Xyz."), NOW),
            "22 Xyz.",
        ),
        # The whole card is dropped (and counted malformed), not just its date.
        (
            lambda: (
                ZAGArenaSource()._parse_events(
                    BeautifulSoup(str(_zag_item("22", "Xyz")), "html.parser"), NOW, {}
                )
                or None
            ),
            "22 Xyz",
        ),
        (
            lambda: BeiChezHeinzSource()._parse_start(
                "", "Samstag 22. Foobar 2025 | Beginn: 20.00 Uhr"
            ),
            "Samstag 22. Foobar 2025 | Beginn: 20.00 Uhr",
        ),
    ],
)
def test_sources_fail_closed_on_unknown_months(
    parse: Callable[[], object], raw_value: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="boringhannover.date_parsing"):
        assert parse() is None

    assert caplog.records[0].date_parse_failure["rawValue"] == raw_value


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("20.11.2025", date(2025, 11, 20)),
        ("Fr, 21.11.25", date(2025, 11, 21)),
        ("31.12.2026 // 17:00", date(2026, 12, 31)),
        ("Samstag 22. November 2025", date(2025, 11, 22)),
        ("AB13JAN2027", date(2027, 1, 13)),
        ("05SEP2026", date(2026, 9, 5)),
        ("programm/2026-12-28", date(2026, 12, 28)),
        # No year: see test_resolve_year.
        ("Am Fr. 08.01.", date(2027, 1, 8)),
        ("Sat 27 January 22:00-10:00", date(2027, 1, 27)),
        ("Sa 15 Februar 21:00", date(2027, 2, 15)),
        # Impossible days are no result, in every notation.
        ("Fr, 31.02.2026", None),
        ("31.02.", None),
        ("2026-02-31", None),
        ("31FEB2026", None),
        ("31. Februar", None),
        ("29.02.2027", None),
        ("Beginn 20 Uhr", None),
        ("VVK 13,61 €", None),
        ("not a date", None),
        ("", None),
    ],
)
def test_parse_day(
    text: str, expected: date | None, caplog: pytest.LogCaptureFixture
) -> None:
    assert parse_day(text, source_key="test", now=NOW) == expected
    if expected is not None:
        assert not caplog.records


def test_a_day_without_a_year_needs_the_run_clock() -> None:
    assert parse_day("08.01.", source_key="test") is None


@pytest.mark.parametrize(
    ("today", "month", "day", "expected"),
    [
        # Year rollover, seen from both sides.
        ("2026-12-22", 1, 5, date(2027, 1, 5)),
        ("2026-12-31", 12, 31, date(2026, 12, 31)),
        ("2027-01-01", 12, 31, date(2026, 12, 31)),
        ("2027-01-01", 1, 1, date(2027, 1, 1)),
        # A day the page still lists is past; beyond the grace it is next year's.
        ("2026-12-22", 12, 21, date(2026, 12, 21)),
        ("2026-12-22", 11, 22, date(2026, 11, 22)),
        ("2026-12-22", 11, 21, date(2027, 11, 21)),
        # 29 February exists only in a leap year.
        ("2027-12-20", 2, 29, date(2028, 2, 29)),
        ("2026-12-22", 2, 29, None),
        ("2026-12-22", 13, 1, None),
    ],
)
def test_resolve_year(today: str, month: int, day: int, expected: date | None) -> None:
    now = datetime.fromisoformat(today).replace(hour=23, minute=59, tzinfo=BERLIN_TZ)

    assert resolve_year(month, day, now) == expected


def test_resolve_year_uses_the_berlin_day() -> None:
    """00:30 on 1 January in Hannover is still December in UTC."""
    now = datetime.fromisoformat("2026-12-31T23:30:00+00:00")

    assert resolve_year(12, 2, now) == date(2026, 12, 2)
    assert resolve_year(12, 1, now) == date(2027, 12, 1)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # "Beginn" wins, wherever "Einlass" stands.
        ("Einlass 19:00 | Beginn 20:00 · 20.11.2025", (20, 0)),
        ("Beginn 20:00 Uhr Einlass 19:00 Uhr", (20, 0)),
        ("Einlass: | 19.00 Uhr | Beginn: | 20.00 Uhr", (20, 0)),
        ("Einlass: 18:30 Uhr\n/ Beginn: 19:30 Uhr", (19, 30)),
        ("Einlass / Beginn:\n23 Uhr", (23, 0)),
        ("19 Uhr Einlass, 20 Uhr Beginn", (20, 0)),
        ("20:00 Uhr | Einlass 19:00 Uhr", (20, 0)),
        ("Das Konzert beginnt um 20 Uhr", (20, 0)),
        # Without a label the first time counts, the end of a range does not.
        ("Sa | 22.11.2025 | 18:30 Uhr", (18, 30)),
        ("Sat 27 January 22:00-10:00", (22, 0)),
        ("14 bis 18 Uhr", (14, 0)),
        ("Ab 23 Uhr", (23, 0)),
        ("24 Uhr", (24, 0)),
        # Doors, closing and box office times are not a start.
        ("Einlass 19:00 Uhr", None),
        ("Einlass ist ab 19 Uhr", None),
        ("Ende 21:30", None),
        ("Abendkasse ab 19 Uhr", None),
        ("Eintritt frei bis 23 Uhr", None),
        # Dates, prices and ages are not times.
        ("20.11.2025", None),
        ("Fr 20.10. Beginn siehe Website", None),
        ("Beginn: 20.10.", None),
        ("VVK 13,61€, AK 15.00 €, ab 18 Jahren", None),
        ("18.30", None),
        ("Beginn 25:00", None),
        ("Beginn 24:30", None),
        ("", None),
    ],
)
def test_parse_start_time(text: str, expected: tuple[int, int] | None) -> None:
    assert parse_start_time(text) == expected


def test_labelled_text_ignores_other_times() -> None:
    """A live box office line, which stands before the real start."""
    text = "Abendkasse: | bis 23:30 Uhr mit Gutschein 3,- € | Treffen 21 Uhr"

    assert parse_start_time(text, labelled=True) is None
    assert parse_start_time(f"{text} | Beginn: | 22.30 Uhr", labelled=True) == (22, 30)


def test_a_row_without_a_time_keeps_its_day_and_states_no_hour() -> None:
    start = parse_event_start("20.01.2027", source_key="test")

    assert start is not None
    assert (start.day, start.clock) == (date(2027, 1, 20), None)
    assert start.metadata() == {"time_confidence": "fallback"}
    assert start.at.date() == start.day


def test_midnight_24_uhr_stays_on_the_evening_it_is_listed_under() -> None:
    start = parse_event_start("02.10.2026, 24 Uhr", source_key="test")

    assert start is not None
    assert start.at == datetime(2026, 10, 2, 23, 59, tzinfo=BERLIN_TZ)
    assert start.metadata()["time"] == "24:00"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-28", EventStart(date(2026, 12, 28))),
        ("2026-12-28 20:00:00", EventStart(date(2026, 12, 28), Clock(20, 0))),
        ("2026-12-28T20:00:00+01:00", EventStart(date(2026, 12, 28), Clock(20, 0))),
        # UTC late in the evening is the next Berlin day.
        ("2026-12-28T23:30:00.000Z", EventStart(date(2026, 12, 29), Clock(0, 30))),
        # Midnight is what a feed writes for a date without a time.
        ("2026-12-28T00:00:00+01:00", EventStart(date(2026, 12, 28))),
        ("2026-02-31T20:00:00", None),
        ("soon", None),
        ("", None),
    ],
)
def test_parse_iso_start(value: str, expected: EventStart | None) -> None:
    assert parse_iso_start(value) == expected


@pytest.mark.parametrize(
    ("day", "utc", "offset"),
    [
        # Clocks go forward on 29 March and back on 25 October 2026.
        ("28.03.2026", "2026-03-28T19:00:00Z", 1),
        ("29.03.2026", "2026-03-29T18:00:00Z", 2),
        ("24.10.2026", "2026-10-24T18:00:00Z", 2),
        ("25.10.2026", "2026-10-25T19:00:00Z", 1),
    ],
)
def test_start_times_are_berlin_wall_time_across_both_dst_changes(
    day: str, utc: str, offset: int
) -> None:
    stated = parse_event_start(f"{day} | 20:00 Uhr", source_key="test")

    assert stated is not None
    assert stated == parse_iso_start(utc)
    assert stated.at.utcoffset() == timedelta(hours=offset)
    assert stated.at == datetime.fromisoformat(utc)


@pytest.mark.parametrize("day", ["29.03.2026", "25.10.2026"])
def test_a_start_inside_the_dst_change_keeps_its_stated_time(day: str) -> None:
    """02:30 is skipped in March and happens twice in October."""
    start = parse_event_start(f"{day} | 02:30 Uhr", source_key="test")

    assert start is not None
    assert start.metadata()["time"] == "02:30"
    assert start.at.strftime("%d.%m.%Y %H:%M") == f"{day} 02:30"


@pytest.mark.parametrize("clock", ["", " | 23:30 Uhr", " | 24 Uhr"])
@pytest.mark.parametrize("now", [NOW, datetime(2026, 10, 18, 9, 0, tzinfo=BERLIN_TZ)])
def test_the_last_day_of_the_lookahead_window_is_listed(
    now: datetime, clock: str
) -> None:
    """The window ends with its last day, across New Year and the DST change."""
    last_day = now.date() + timedelta(days=EVENT_LOOKAHEAD_DAYS)

    def listed(day: date) -> bool:
        start = parse_event_start(f"{day:%d.%m.}{clock}", source_key="test", now=now)
        assert start is not None
        assert start.day == day
        event = Event(
            title="Show",
            date=start.at,
            venue="Venue",
            url="https://example.com",
            category="radar",
            metadata={**start.metadata()},
        )
        return event.is_within_next_days(EVENT_LOOKAHEAD_DAYS, now=now)

    assert listed(last_day)
    assert not listed(last_day + timedelta(days=1))


def test_sources_take_the_run_clock_and_leave_time_parsing_to_the_shared_parser() -> (
    None
):
    """A second clock or a private fallback hour is how they drifted apart."""
    sources_dir = Path(__file__).parents[1] / "src" / "boringhannover" / "sources"
    offenders = [
        (path.name, forbidden)
        for path in sources_dir.rglob("*.py")
        for forbidden in ("datetime.now(", "date.today(", "strptime(", '"20:00"')
        if forbidden in path.read_text(encoding="utf-8")
    ]

    assert offenders == []


def test_sources_do_not_read_german_month_map_directly() -> None:
    sources_dir = Path(__file__).parents[1] / "src" / "boringhannover" / "sources"
    direct_users = [
        path.relative_to(sources_dir)
        for path in sources_dir.rglob("*.py")
        if "GERMAN_MONTH_MAP" in path.read_text(encoding="utf-8")
    ]

    assert direct_users == []
