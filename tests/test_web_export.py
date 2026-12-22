"""The web_events.json contract the frontend builds from."""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING

import pytest

from boringhannover.constants import BERLIN_TZ
from boringhannover.event_time import CONFIRMED_TIME, FALLBACK_TIME, get_display_time
from boringhannover.exporters import archive_weekly_data, export_web_json
from boringhannover.languages import LANGUAGE_CODES
from boringhannover.models import Event
from boringhannover.output import export_run
from boringhannover.sources.cinema.apollokino import ApollokinoSource
from boringhannover.sources.cinema.astor import AstorSource


if TYPE_CHECKING:
    from pathlib import Path


def _event(title: str, hour: int, minute: int = 0, **metadata: object) -> Event:
    return Event(
        title=title,
        date=datetime(2026, 7, 4, hour, minute, tzinfo=BERLIN_TZ),
        venue=str(metadata.pop("venue", "Venue")),
        url=f"https://example.com/{title.casefold().replace(' ', '-')}",
        category=str(metadata.pop("category", "radar")),  # type: ignore[arg-type]
        metadata=metadata,
    )


def _export(tmp_path: Path, movies: list[Event], concerts: list[Event]) -> dict:
    export_web_json(
        movies,
        concerts,
        tmp_path,
        27,
        2026,
        generated_at=datetime(2026, 7, 26, 16, 8, tzinfo=BERLIN_TZ),
    )
    return json.loads((tmp_path / "web_events.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("confidence", "displayed"),
    [(CONFIRMED_TIME, "19:30"), (FALLBACK_TIME, None)],
)
def test_only_confirmed_times_are_displayed(
    confidence: str, displayed: str | None
) -> None:
    event = _event("Show", 19, 30, time="19:30", time_confidence=confidence)

    assert get_display_time(event) == displayed


def test_concerts_carry_null_fallback_times_and_canonical_genres(
    tmp_path: Path,
) -> None:
    data = _export(
        tmp_path,
        [],
        [
            _event(
                "Date Only",
                20,
                time="20:00",
                time_confidence=FALLBACK_TIME,
                genre="Mit Big Honey",
            ),
            _event(
                "Confirmed",
                19,
                30,
                time="19:30",
                time_confidence=CONFIRMED_TIME,
                genre="Garage Punk",
            ),
        ],
    )

    assert [
        (c["title"], c["time"], c["timeConfidence"], c["genre"])
        for c in data["concerts"]
    ] == [
        ("Confirmed", "19:30", CONFIRMED_TIME, "Punk / Hardcore"),
        ("Date Only", None, FALLBACK_TIME, None),
    ]


def test_movies_keep_canonical_venue_names(tmp_path: Path) -> None:
    data = _export(
        tmp_path,
        [
            _event("Astor Film", 18, venue="Astor Grand Cinema", category="movie"),
            _event(
                "Apollo Film", 22, 30, venue="Apollokino Hannover", category="movie"
            ),
        ],
        [],
    )

    assert [movie["venue"] for movie in data["movies"][0]["movies"]] == [
        "Astor Grand Cinema",
        "Apollokino Hannover",
    ]


def test_meta_has_a_machine_readable_timestamp_for_the_same_instant(
    tmp_path: Path,
) -> None:
    """Freshness checks need an unambiguous export time, including year/offset."""
    meta = _export(tmp_path, [], [])["meta"]

    parsed = datetime.fromisoformat(meta["updatedAtISO"])
    assert parsed == datetime(2026, 7, 26, 16, 8, tzinfo=BERLIN_TZ)
    assert parsed.strftime("%a %d %b %H:%M") == meta["updatedAt"]


@pytest.mark.parametrize(
    ("now", "day", "displayed", "week"),
    [
        # ISO week 2026-W01 already runs in December 2025 (#155).
        ("2025-12-29", "2025-12-30", "30 Dez", (2026, 1)),
        ("2025-12-29", "2026-01-02", "2 Jan 2026", (2026, 1)),
        # ISO week 2026-W53 still runs in January 2027.
        ("2027-01-01", "2027-01-02", "2 Jan", (2026, 53)),
    ],
)
def test_dates_state_their_year_only_outside_the_calendar_year(
    tmp_path: Path, now: str, day: str, displayed: str, week: tuple[int, int]
) -> None:
    event = Event(
        title="New Year Show",
        date=datetime.fromisoformat(f"{day}T20:00:00+01:00"),
        venue="Venue",
        url="https://example.com/show",
        category="radar",
    )
    export_run(
        {
            "movies_this_week": [],
            "big_events_radar": [event],
            "source_outcomes": [],
        },
        tmp_path,
        now=datetime.fromisoformat(f"{now}T12:00:00+01:00"),
    )

    data = json.loads((tmp_path / "web_events.json").read_text(encoding="utf-8"))
    assert data["concerts"][0]["date"] == displayed
    # The week label and the archive name keep the ISO year.
    assert (data["meta"]["year"], data["meta"]["week"]) == week
    assert (tmp_path / "archive" / f"{week[0]}-W{week[1]:02d}.json").exists()


@pytest.mark.parametrize(
    ("label", "language", "subtitles"),
    [
        ("Sprache: Englisch", "EN", None),
        ("Sprache: Japanisch, Untertitel: Deutsch", "JA", "DE"),
        ("Sprache: Koreanisch, Untertitel: Englisch", "KO", "EN"),
        ("Sprache: Türkisch, Untertitel: Deutsch", "TR", "DE"),
        ("Sprache: Deutsch, Untertitel: Englisch", "DE", "EN"),
        # Subtitles alone do not state the spoken language.
        ("Untertitel: Deutsch", None, "DE"),
        # No code is better than an invented one.
        ("Sprache: Klingonisch, Untertitel: Deutsch", None, "DE"),
        ("", None, None),
    ],
)
def test_movie_languages_are_iso_639_1(
    tmp_path: Path, label: str, language: str | None, subtitles: str | None
) -> None:
    movie = _event("Film", 20, category="movie", language=label)

    (day,) = _export(tmp_path, [movie], [])["movies"]

    assert (day["movies"][0]["language"], day["movies"][0]["subtitles"]) == (
        language,
        subtitles,
    )


def test_every_language_apollokino_derives_has_a_code() -> None:
    names = {
        *ApollokinoSource._LANGUAGE_BY_CODE.values(),
        *ApollokinoSource._LANGUAGE_BY_NAME.values(),
    }
    assert {name for name in names if name.casefold() not in LANGUAGE_CODES} == set()


def test_archive_keeps_the_astor_facts_the_website_does_not_show(
    tmp_path: Path,
) -> None:
    """Synopsis, trailer, cast and poster look unused, but the archive has them."""
    events = AstorSource()._parse_response(
        {
            "movies": [
                {
                    "id": 1,
                    "name": "Jaws",
                    "minutes": 124,
                    "poster": {"src": "https://example.com/jaws.jpg"},
                    "translations": [
                        {"language": "en", "descShort": "A shark."},
                        {"language": "de", "descShort": "Ein Hai."},
                    ],
                    "trailers": [{"url720": "https://example.com/jaws-trailer"}],
                    "casts": [{"function": "Regie", "name": "Steven Spielberg"}],
                }
            ],
            "performances": [
                {
                    "movieId": 1,
                    "begin": "2026-07-28T20:00:00+02:00",
                    "language": "Sprache: Englisch",
                }
            ],
        }
    )

    archive_weekly_data(events, [], tmp_path, 31, 2026)

    (movie,) = json.loads((tmp_path / "archive/2026-W31.json").read_text())["movies"]
    facts = ("synopsis", "trailer_url", "cast", "poster_url")
    assert {key: movie["metadata"][key] for key in facts} == {
        "synopsis": "Ein Hai.",
        "trailer_url": "https://example.com/jaws-trailer",
        "cast": [{"role": "Regie", "name": "Steven Spielberg"}],
        "poster_url": "https://example.com/jaws.jpg",
    }


@pytest.mark.parametrize(
    ("rating", "exported"),
    [({"rating": 0}, "FSK0"), ({"rating": None}, None), ({}, None)],
)
def test_fsk_0_is_a_rating_and_a_missing_one_is_not(
    tmp_path: Path, rating: dict[str, int | None], exported: str | None
) -> None:
    movie = {"id": 1, "name": "Das NEINhorn", "minutes": 80, **rating}
    showing = {
        "movieId": 1,
        "begin": "2026-07-28T16:00:00+02:00",
        "language": "Sprache: Englisch",
    }
    events = AstorSource()._parse_response(
        {"movies": [movie], "performances": [showing]}
    )
    assert events[0].metadata["rating"] == rating.get("rating")

    (day,) = _export(tmp_path, events, [])["movies"]
    assert day["movies"][0]["rating"] == exported


@pytest.mark.parametrize(
    ("field", "at_limit", "error"),
    [
        ("title", "x" * 200, "Title too long"),
        ("venue", "x" * 100, "Venue name too long"),
        ("url", "https://example.com/".ljust(500, "x"), "URL too long"),
    ],
)
def test_event_refuses_text_past_its_limit(
    field: str, at_limit: str, error: str
) -> None:
    values = {"title": "Show", "venue": "LUX", "url": "https://example.com/"}
    when = datetime(2026, 7, 4, 20, 0, tzinfo=BERLIN_TZ)

    Event(**{**values, field: at_limit}, date=when, category="radar")
    with pytest.raises(ValueError, match=error):
        Event(**{**values, field: at_limit + "x"}, date=when, category="radar")
