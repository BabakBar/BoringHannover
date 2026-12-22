"""Source parsing: each source turns a captured or minimal page into Events."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from bs4 import BeautifulSoup

from boringhannover.aggregator import fetch_all_events
from boringhannover.constants import BERLIN_TZ
from boringhannover.date_parsing import Clock, EventStart
from boringhannover.event_time import CONFIRMED_TIME, FALLBACK_TIME, get_display_time
from boringhannover.exporters import export_web_json
from boringhannover.occasions import Admission, Occurrence, Place
from boringhannover.source_outcomes import (
    ItemCounts,
    SourceOutcome,
    publication_refusal,
)
from boringhannover.sources.base import create_http_client, get_all_sources
from boringhannover.sources.cinema.apollokino import ApollokinoSource
from boringhannover.sources.cinema.astor import AstorSource
from boringhannover.sources.concerts.broncos import BroncosSource
from boringhannover.sources.concerts.erhardt import ErhardtCafeSource
from boringhannover.sources.concerts.faust import FaustSource
from boringhannover.sources.concerts.glocke import GlockseeSource
from boringhannover.sources.concerts.hc_venues import (
    CapitolSource,
    HCVenueSource,
    SwissLifeHallSource,
)
from boringhannover.sources.concerts.kulturpalast_linden import (
    KulturpalastLindenSource,
)
from boringhannover.sources.concerts.lux import LuxSource
from boringhannover.sources.concerts.pavillon import PavillonSource
from boringhannover.sources.concerts.platzprojekt import PlatzprojektSource
from boringhannover.sources.concerts.punkrock_konzerte import (
    PunkrockKonzerteSource,
)
from boringhannover.sources.concerts.weltspiele import WeltspieleSource
from boringhannover.sources.concerts.zag_arena import ZAGArenaSource
from boringhannover.sources.sports.hannover_96 import Hannover96Source
from conftest import serve_christmas_calendar


if TYPE_CHECKING:
    from collections.abc import Callable

    from boringhannover.models import Event
    from boringhannover.sources.base import BaseSource
    from conftest import LocalSite


FIXTURES = Path(__file__).parent / "fixtures"
SOURCES_DIR = Path(__file__).parents[1] / "src" / "boringhannover" / "sources"
NOW = datetime(2026, 7, 26, 12, 0, tzinfo=BERLIN_TZ)


def test_christmas_city_calendar_reaches_export_with_supported_schedules(
    local_site: LocalSite, tmp_path: Path
) -> None:
    source = serve_christmas_calendar(local_site)
    status, listing = local_site.pages["/christmas"]
    card = BeautifulSoup(listing, "html.parser").select_one("article")
    original = str(card)
    link = str(card.select_one("a.content__read-more")["href"])
    local_site.pages["/christmas"] = (
        status,
        listing
        + original
        + original.replace(link, "https://unrelated.test/foreign-event")
        + original.replace(
            link, "/Veranstaltungskalender/Weihnachten/unselected-activity"
        ),
    )
    now = datetime(2026, 11, 6, 12, tzinfo=BERLIN_TZ)
    result = fetch_all_events(sources={"christmas": source}, now=now)
    assert result["movies_this_week"] == result["big_events_radar"] == []
    assert result["source_outcomes"][-1].completion == "complete"
    occasions = {item.slug: item for item in result["city_occasions"]}
    assert set(occasions) == {
        "magische-lichterwelten-im-zoo",
        "weihnachtsdorf-auf-dem-lindener-berg",
        "weihnachtsdorf-am-hauptbahnhof",
        "weihnachtsmarkt-hannover",
        "weihnachtsmarkt-lister-meile",
        "weihnachtsmarkt-in-kirchrode",
        "designachten",
        "weihnachtsmarkt-in-gross-buchholz",
        "weihnachtsmarkt-in-vinnhorst",
        "adventsmarkt-in-doehren",
        "weihnachtsmarkt-rund-um-die-bethlehemkirche",
        "weihnachtsmarkt-der-sportfreunde-anderten",
    }
    assert local_site.requests[0] == "/christmas"
    assert local_site.requests[1].startswith("/api/v1/view/560429/10/10/line?")
    market = occasions["weihnachtsmarkt-hannover"]
    assert (market.id, market.name, market.start_date, market.end_date) == (
        "hannover-festivals:weihnachtsmarkt-hannover",
        "Weihnachtsmarkt Hannover",
        date(2026, 11, 23),
        date(2026, 12, 22),
    )
    # A separately listed street/square is an address even without a house number.
    assert market.place == Place(
        venue="Weihnachtsmarkt an der Marktkirche",
        street="Am Markte",
        postal_code="30159",
        locality="Hannover",
    )
    assert market.admission == (Admission(price="free"),)
    assert market.occurrences == tuple(
        Occurrence(date(2026, 11, 23) + timedelta(days=n), "11:00", "21:00")
        for n in range(30)
    )
    lindener = occasions["weihnachtsdorf-auf-dem-lindener-berg"]
    assert lindener.schedule_confidence == "discrete"
    assert lindener.occurrences == tuple(
        Occurrence(
            date(2026, 11, 20) + timedelta(days=week * 7 + day),
            "16:00" if day == 0 else "14:00",
            "20:00",
        )
        for week in range(5)
        for day in range(3)
    )
    station = occasions["weihnachtsdorf-am-hauptbahnhof"]
    assert station.end_date == date(2026, 12, 30)
    assert station.occurrences == tuple(
        Occurrence(
            date(2026, 11, 23) + timedelta(days=n),
            "11:00",
            "14:00" if n == 31 else "21:00",
        )
        for n in range(38)
        if n != 32
    )
    zoo = occasions["magische-lichterwelten-im-zoo"]
    assert zoo.schedule_confidence == "discrete"
    expected = []
    for first, last, weekdays in [
        (date(2026, 11, 17), date(2026, 12, 23), {1, 2, 3, 4, 5, 6}),
        (date(2026, 12, 25), date(2027, 1, 10), set(range(7))),
        (date(2027, 1, 15), date(2027, 1, 31), {4, 5, 6}),
        (date(2027, 2, 1), date(2027, 2, 2), set(range(7))),
    ]:
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            if day.weekday() in weekdays and day != date(2026, 12, 31):
                expected.append(Occurrence(day, "17:00", "22:00"))
    assert zoo.occurrences == tuple(expected)
    assert [(item.label, item.price, item.is_from) for item in zoo.admission] == [
        ("Erwachsene", "€23.80", True),
        ("Kinder (5-17 Jahre)", "€14.80", True),
    ]
    assert zoo.end_date == date(2027, 2, 2)
    assert "24.12.2026" in zoo.hours_text and "31.12.2026" in zoo.hours_text
    export_web_json(
        [],
        [],
        tmp_path,
        45,
        2026,
        occasion_definitions=[*occasions.values(), market],
        generated_at=now,
    )
    manifest = json.loads((tmp_path / "web_events.json").read_text())
    exported = {item["slug"]: item for item in manifest["occasions"]}
    assert set(exported) == set(occasions) - {
        "weihnachtsmarkt-der-sportfreunde-anderten"
    }
    assert len(manifest["occasions"]) == 11
    assert len(list((tmp_path / "occasions").glob("*.json"))) == 11
    assert exported[market.slug]["endDate"] == "2026-12-22"
    assert exported[market.slug]["occurrences"][-1] == {
        "date": "2026-12-06",
        "startTime": "11:00",
        "endTime": "21:00",
    }
    assert exported[lindener.slug]["occurrences"] == [
        {"date": str(item.date), "startTime": item.start_time, "endTime": item.end_time}
        for item in lindener.occurrences
        if item.date <= date(2026, 12, 6)
    ]
    assert exported[zoo.slug]["occurrences"] == [
        {"date": str(item.date), "startTime": "17:00", "endTime": "22:00"}
        for item in expected
        if item.date <= date(2026, 12, 6)
    ]
    assert exported[zoo.slug]["admission"] == [
        {"label": "Erwachsene", "price": "€23.80", "isFrom": True},
        {"label": "Kinder (5-17 Jahre)", "price": "€14.80", "isFrom": True},
    ]
    assert all(
        item["sourceUrl"].startswith("https://www.hannover.de/")
        and item["description"].endswith("See the source for details.")
        for item in exported.values()
    )


@pytest.mark.parametrize("failure", ["listing", "pagination", "unreadable-card"])
def test_christmas_discovery_gaps_refuse_publication(
    local_site: LocalSite, failure: str
) -> None:
    source = serve_christmas_calendar(local_site)
    if failure == "listing":
        local_site.pages["/christmas"] = (503, "maintenance")
    elif failure == "pagination":
        local_site.pages["/api/v1/view/560429/10/10/line"] = (503, "maintenance")
    else:
        status, listing = local_site.pages["/christmas"]
        local_site.pages["/christmas"] = (
            status,
            listing.replace("23.11.2026 bis 22.12.2026", "Termin folgt", 1),
        )
    result = fetch_all_events(sources={"christmas": source})
    outcome = result["source_outcomes"][-1]
    assert (outcome.state, outcome.completion, outcome.count) == (
        "failed" if failure == "listing" else "partial",
        "incomplete",
        {"listing": 0, "pagination": 10, "unreadable-card": 11}[failure],
    )
    refusal = publication_refusal(result, expected_discovery={"christmas"})
    assert refusal.startswith("incomplete occasion discovery:")


# Real LUX description that used to publish as "...das ebenfalls de".
LONG_DESCRIPTION = (
    "Sean Koch kehrt mit einem brandneuen Album und einer noch nie dagewesenen "
    "Show nach Europa zurück. Die „Time Will Tell“-Tour feiert die "
    "Veröffentlichung von Seans drittem Studioalbum, das ebenfalls denselben "
    "Namen trägt."
)


def test_every_source_module_is_discovered_and_registered() -> None:
    """A source the registry never sees silently disappears from the site."""
    expected = sorted(
        ".".join(
            (
                "boringhannover",
                *path.relative_to(SOURCES_DIR.parent).with_suffix("").parts,
            )
        )
        for path in SOURCES_DIR.glob("*/*.py")
        if "@register_source(" in path.read_text(encoding="utf-8")
    )
    # A fresh interpreter, so registration comes from discovery alone.
    registered = subprocess.run(
        [
            sys.executable,
            "-c",
            "from boringhannover.sources import get_all_sources; "
            "print(*sorted({c.__module__ for c in get_all_sources().values()}))",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()

    assert registered == expected


def _soup(name: str) -> BeautifulSoup:
    return BeautifulSoup((FIXTURES / name).read_text(encoding="utf-8"), "html.parser")


def test_astor_keeps_original_versions_and_drops_german_dubs(
    local_site: LocalSite,
) -> None:
    local_site.pages["/program"] = (
        200,
        json.dumps(
            {
                "genres": [{"id": 1, "name": "Drama"}],
                "movies": [
                    {
                        "id": 100,
                        "name": "Test Movie",
                        "minutes": 120,
                        "rating": 12,
                        "year": 2024,
                        "country": "US",
                        "genreIds": [1],
                    }
                ],
                "performances": [
                    {
                        "movieId": 100,
                        "begin": "2024-11-24T19:30:00",
                        "language": "Sprache: Englisch",
                    },
                    {
                        "movieId": 100,
                        "begin": "2024-11-24T22:00:00",
                        "language": "Sprache: Deutsch",
                    },
                ],
            }
        ),
    )

    class LocalAstor(AstorSource):
        API_URL = f"{local_site.url}/program"

    events = LocalAstor().fetch(now=NOW)

    assert len(events) == 1
    assert events[0].title == "Test Movie"
    assert events[0].date.hour == 19
    assert events[0].metadata["duration"] == 120
    assert events[0].metadata["genres"] == ["Drama"]
    assert events[0].metadata["language"] == "Sprache: Englisch"


def _zag_without_a_title(site: LocalSite) -> tuple[type[BaseSource], str]:
    soup = BeautifulSoup(
        (FIXTURES / "zag_arena_listing.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    (title,) = (
        title
        for title in soup.select(ZAGArenaSource.SELECTOR_TITLE)
        if title.get_text(strip=True) == "PUR"
    )
    title.decompose()
    site.pages["/veranstaltungen/"] = (200, str(soup))

    class LocalZAG(ZAGArenaSource):
        URL = f"{site.url}/veranstaltungen/"

    return LocalZAG, ""


def _faust_without_a_title_and_a_failed_page(
    site: LocalSite,
) -> tuple[type[BaseSource], str]:
    # Livemusik listing captured verbatim from kulturzentrum-faust.de on
    # 9 Dec 2026; the first card loses its title, as after a markup change.
    soup = BeautifulSoup(
        (FIXTURES / "faust_livemusik.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    card = soup.select("a.tsrCont")[0]
    for line in card.select(".tmTitle1, .tmTitle2, .tmDaten"):
        line.decompose()
    site.pages["/veranstaltungen.html?rub=2"] = (200, str(soup))
    site.pages["/veranstaltungen.html?rub=1"] = (200, "<html></html>")

    class LocalFaust(FaustSource):
        BASE_URL = site.url

    return LocalFaust, f"{site.url}/veranstaltungen.html?rub=4"


def _astor(payload: object) -> Callable[[LocalSite], tuple[type[BaseSource], str]]:
    def serve(site: LocalSite) -> tuple[type[BaseSource], str]:
        site.pages["/program"] = (200, json.dumps(payload))

        class LocalAstor(AstorSource):
            API_URL = f"{site.url}/program"

        return LocalAstor, ""

    return serve


ASTOR_MOVIES = [
    {"id": 100, "name": "Test Movie"},
    {"id": 200, "name": ""},
]
NO_TITLE = "ValueError: card has no title"
BAD_START = "ValueError: Invalid isoformat string: '24.11.2026 22:00'"
FAUST_NO_TITLE = (
    "ValueError: no title in link "
    "'/veranstaltungen/dezember/101226-geheimkonzert-by-rausgegangen.html'"
)


@pytest.mark.parametrize(
    ("serve", "titles", "outcome"),
    [
        pytest.param(
            _zag_without_a_title,
            [
                "NIGHT OF THE PROMS",
                "KONSTANTINOS ARGIROS \N{EN DASH} ABGESAGT",
                "TESTKONZERT \N{EN DASH} VERSCHOBEN",
            ],
            SourceOutcome.partial(
                "source",
                "fetch",
                3,
                f"1 of 4 items malformed, first: {NO_TITLE}",
                ItemCounts(4, 0, 1, NO_TITLE),
            ),
            id="zag-card-without-title",
        ),
        pytest.param(
            _faust_without_a_title_and_a_failed_page,
            [
                "Smoke Blow",
                "Music Unlimited Bigband",
                "Wisecräcker",
                "Jonathan Zelter",
                "Jonathan Zelter",
                "The Hirsch Effekt",
                "Nickless",
                "Ravyn",
                "The Notwist",
                "STNA",
                "The Busters",
            ],
            SourceOutcome.partial(
                "source",
                "fetch",
                11,
                "{reason}",
                ItemCounts(12, 0, 1, FAUST_NO_TITLE, "{reason}"),
            ),
            id="faust-card-without-title-and-failed-page",
        ),
        # #146: a bad timestamp or an untitled film costs only its own row,
        # and nothing is published as "Unknown".
        pytest.param(
            _astor(
                {
                    "movies": ASTOR_MOVIES,
                    "performances": [
                        {
                            "movieId": 100,
                            "begin": "2026-11-24T19:30:00",
                            "language": "Sprache: Englisch",
                        },
                        {
                            "movieId": 100,
                            "begin": "2026-11-24T20:00:00",
                            "language": "Sprache: Deutsch",
                        },
                        {
                            "movieId": 100,
                            "begin": "24.11.2026 22:00",
                            "language": "Sprache: Englisch",
                        },
                        {
                            "movieId": 200,
                            "begin": "2026-11-24T21:00:00",
                            "language": "Sprache: Englisch",
                        },
                    ],
                }
            ),
            ["Test Movie"],
            SourceOutcome.partial(
                "source",
                "fetch",
                1,
                f"2 of 4 items malformed, first: {BAD_START}",
                ItemCounts(4, 1, 2, BAD_START),
            ),
            id="astor-bad-start-and-untitled-film",
        ),
        pytest.param(
            _astor({"movies": [], "performances": []}),
            [],
            SourceOutcome("source", "fetch", "empty", 0, "unknown", items=ItemCounts()),
            id="astor-valid-empty-programme",
        ),
        pytest.param(
            _astor({"message": "maintenance"}),
            None,
            SourceOutcome(
                "source",
                "fetch",
                "failed",
                0,
                "incomplete",
                "ValueError: Astor payload has no performances list",
            ),
            id="astor-unexpected-payload",
        ),
    ],
)
def test_broken_items_are_counted_not_hidden(
    serve: Callable[[LocalSite], tuple[type[BaseSource], str]],
    titles: list[str] | None,
    outcome: SourceOutcome,
    local_site: LocalSite,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A redesigned card used to vanish at DEBUG and the venue looked quiet
    (#145). Through the real fetch and aggregation, every candidate is
    counted, the good neighbours stay, and the outcome says what was lost."""
    source, failed_page = serve(local_site)
    reason = (
        f"rub=4 failed: HTTPStatusError: Client error '404 Not Found' for url "
        f"'{failed_page}'"
    )
    if outcome.items is not None and outcome.items.incomplete:
        outcome = replace(
            outcome,
            reason=reason,
            items=replace(outcome.items, incomplete=reason),
        )

    if titles is None:
        with pytest.raises(ValueError, match="no performances list"):
            source().fetch(now=NOW)
    else:
        assert [event.title for event in source().fetch(now=NOW)] == titles

    data = fetch_all_events(sources={"source": source})

    assert data["source_outcomes"] == [outcome]
    if outcome.state == "partial":
        assert f"Source source is partial: {outcome.reason}" in caplog.text


class TestApollokino:
    @staticmethod
    def _fetch(local_site: LocalSite, html: str) -> list:
        local_site.pages["/?mp=OmU-Nachtstudio"] = (200, html)

        class LocalApollokino(ApollokinoSource):
            PAGE_URL = f"{local_site.url}/?mp=OmU-Nachtstudio"

        return LocalApollokino().fetch(now=NOW)

    def test_parses_captured_omu_page(self, local_site: LocalSite) -> None:
        html = (FIXTURES / "apollokino_omu.html").read_text(encoding="utf-8")

        event = self._fetch(local_site, html)[0]

        assert event.category == "movie"
        assert event.title == "THE MASTERMIND"
        assert event.date.strftime("%H:%M") == "22:30"
        assert event.metadata["poster_url"].endswith(
            "/filme/00005138/plakat00005138.jpg"
        )
        assert event.url.endswith("/?v=&film=filme/00005138&anmerk=OmU-Nachtstudio")
        assert event.metadata["original_version"] is True

    def test_rejects_rows_without_omu_marker_and_blacklisted_hosts(
        self, local_site: LocalSite
    ) -> None:
        html = """
        <div class="datumzeile">Freitag, 02.01.2026</div>
        <table class="filmtabelle"><tr><td>
          <table class="tagestabelle">
            <tr><td>
              <a href="/?v=&film=filme/00001"><h2 class="filmtitel">22:30: Ein Film</h2></a>
              <div class="filmanmerkung">Premiere</div>
            </td></tr>
            <tr><td>
              <a href="/?v=&film=filme/00002"><h2 class="filmtitel">23:00: DESiMO Spezial</h2></a>
              <div class="filmanmerkung">OmU-Nachtstudio</div>
            </td></tr>
            <tr><td>
              <a href="/?v=&film=filme/00003"><h2 class="filmtitel">22:30: Echter Film</h2></a>
              <div class="filmanmerkung">OmU-Nachtstudio</div>
            </td></tr>
          </table>
        </td></tr></table>
        """

        assert [e.title for e in self._fetch(local_site, html)] == ["Echter Film"]

    def test_detail_page_metadata(self) -> None:
        meta = ApollokinoSource()._extract_metadata(_soup("apollokino_detail.html"))

        assert meta["duration"] == 124
        assert meta["rating"] == 16
        assert meta["year"] == 1975
        assert meta["country"].lower().startswith("usa")
        assert meta["language"] == "Sprache: Englisch, Untertitel: Deutsch"
        assert meta["trailer_url"] == "https://www.youtube.com/watch?v=bBBBbadAkwM"
        assert {"role": "Regie", "name": "Steven Spielberg"} in meta["cast"]
        assert {"role": "Darsteller", "name": "Roy Scheider"} in meta["cast"]
        assert "Steven Spiebergs Hai-Blockbuster" in meta["synopsis"]
        assert "Lexikon des internationalen Films" in meta["synopsis"]

    def test_fetches_details_for_a_late_show_on_the_last_day(
        self, local_site: LocalSite
    ) -> None:
        """A 22:30 show on day 14 gets its details for a run at 10:00 (#45)."""
        local_site.pages["/"] = (
            200,
            (FIXTURES / "apollokino_detail.html").read_text(encoding="utf-8"),
        )

        class LocalApollokino(ApollokinoSource):
            PAGE_URL = f"{local_site.url}/?mp=OmU-Nachtstudio"

        row = BeautifulSoup(
            '<table><tr><td><a href="/?v=&film=filme/00005138">'
            '<h2 class="filmtitel">22:30: THE MASTERMIND</h2></a>'
            '<div class="filmanmerkung">OmU-Nachtstudio</div></td></tr></table>',
            "html.parser",
        ).find("tr")
        now = datetime(2025, 12, 16, 10, 0, tzinfo=BERLIN_TZ)
        with create_http_client() as client:
            event = LocalApollokino()._parse_row(row, date(2025, 12, 30), client, now)

        assert event is not None
        assert event.date == datetime(2025, 12, 30, 22, 30, tzinfo=BERLIN_TZ)
        assert event.metadata["duration"] == 124

    def test_failed_detail_fetch_degrades_to_no_metadata(
        self, local_site: LocalSite
    ) -> None:
        meta = ApollokinoSource()._fetch_detail_metadata(f"{local_site.url}/missing")

        assert meta == {}

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                # Live filmdaten: price hint, double colon, trailing "u.a.".
                "GB 2026, 134 Min. (+-,50€), ab 16 J., "
                "R:  Emerald Fennell, mit: : Margot Robbie, Jacob Elordi, Hong Chau u.a.",
                {
                    "year": 2026,
                    "duration": 134,
                    "rating": 16,
                    "country": "GB",
                    "cast": [
                        {"role": "Regie", "name": "Emerald Fennell"},
                        {"role": "Darsteller", "name": "Margot Robbie"},
                        {"role": "Darsteller", "name": "Jacob Elordi"},
                        {"role": "Darsteller", "name": "Hong Chau"},
                    ],
                },
            ),
            (
                # Director must stop at "Länge:" when no "mit:" follows.
                "DE 2024, R: Wim Wenders, Länge: 99 Min., FSK 12",
                {"cast": [{"role": "Regie", "name": "Wim Wenders"}]},
            ),
        ],
    )
    def test_filmdaten(self, text: str, expected: dict) -> None:
        parsed = ApollokinoSource()._parse_filmdaten(text)

        assert {key: parsed[key] for key in expected} == expected

    @pytest.mark.parametrize(
        ("country", "expected"),
        [
            ("USA", "Sprache: Englisch, Untertitel: Deutsch"),
            ("GB", "Sprache: Englisch, Untertitel: Deutsch"),
            ("JP", "Sprache: Japanisch, Untertitel: Deutsch"),
            ("Deutschland", "Sprache: Deutsch, Untertitel: Deutsch"),
            ("Großbritannien", "Sprache: Englisch, Untertitel: Deutsch"),
            ("Polen", "Sprache: Polnisch, Untertitel: Deutsch"),
            # "at" inside "australien" must not match the AT code.
            ("Australien", "Sprache: Englisch, Untertitel: Deutsch"),
            # Several countries or an unknown one: never guess the language.
            ("GB/F", "Untertitel: Deutsch"),
            ("Deutschland, Frankreich", "Untertitel: Deutsch"),
            ("Atlantis", "Untertitel: Deutsch"),
            ("", "Untertitel: Deutsch"),
        ],
    )
    def test_language_from_country(self, country: str, expected: str) -> None:
        assert ApollokinoSource._derive_language_from_country(country) == expected

    @pytest.mark.parametrize(
        ("note", "derived", "expected"),
        [
            # Notes from the live programme, 22 Dec 2026 (#156).
            (
                "OmU-Nachtstudio \N{EN DASH} dtOmeU",
                "Untertitel: Deutsch",
                "Sprache: Deutsch, Untertitel: Englisch",
            ),
            (
                "OmU-Nachtstudio \N{EN DASH} engl. OmU",
                "Untertitel: Deutsch",
                "Sprache: Englisch, Untertitel: Deutsch",
            ),
            (
                "OmU-Nachtstudio-jap. OmU",
                "Sprache: Englisch, Untertitel: Deutsch",
                "Sprache: Japanisch, Untertitel: Deutsch",
            ),
            (
                "OmU-Nachtstudio - kor. OmU",
                "",
                "Sprache: Koreanisch, Untertitel: Deutsch",
            ),
            # The title names it instead, or names two languages.
            (
                "OmU-Nachtstudio Oldboy-kor. OmU",
                "",
                "Sprache: Koreanisch, Untertitel: Deutsch",
            ),
            (
                "OmU-Nachtstudio HARD BOILED -chin./engl. OmU",
                "",
                "Untertitel: Deutsch",
            ),
            # A note without a version leaves the country's language alone.
            *[
                (
                    note,
                    "Sprache: Englisch, Untertitel: Deutsch",
                    "Sprache: Englisch, Untertitel: Deutsch",
                )
                for note in (
                    "OmU-Nachtstudio",
                    "OmU-nachtstudio",
                    "OmU-Nachtstudio-",
                    "OmU-Nachtstudio \N{EN DASH}",
                )
            ],
            # No spoken language named, or one we do not know: only subtitles.
            (
                "OmU-Nachtstudio - OmeU",
                "Sprache: Dänisch, Untertitel: Deutsch",
                "Sprache: Dänisch, Untertitel: Englisch",
            ),
            ("OmU-Nachtstudio - klingon. OmeU", "", "Untertitel: Englisch"),
            ("OmU-Nachtstudio", "", "Untertitel: Deutsch"),
        ],
    )
    def test_language_from_note(self, note: str, derived: str, expected: str) -> None:
        assert ApollokinoSource._language_from_note(note, derived) == expected


def _broncos_card(
    *, href: str | None, start: str | None, title: str | None, tagline: str = ""
) -> str:
    inner = "".join(
        [
            f'<time class="event__start-time" datetime="{start}">x</time>'
            if start
            else "",
            f'<h3 class="event__title">{title}</h3>' if title else "",
            f'<span class="event__tagline">{tagline}</span>' if tagline else "",
        ]
    )
    if href is None:
        return f'<article class="event">{inner}</article>'
    return f'<article class="event"><a class="event__link" href="{href}">{inner}</a></article>'


class TestBroncos:
    @staticmethod
    def _fetch(local_site: LocalSite, cards: list[str]) -> list:
        local_site.pages["/ort/broncos"] = (200, "".join(cards))

        class LocalBroncos(BroncosSource):
            URL = f"{local_site.url}/ort/broncos"

        return LocalBroncos().fetch(now=NOW)

    def test_parses_cards_and_skips_incomplete_ones(
        self, local_site: LocalSite
    ) -> None:
        events = self._fetch(
            local_site,
            [
                _broncos_card(
                    href="/event/test?date=2026-01-23",
                    start="2026-01-23T20:00:00+01:00",
                    title="Test Band",
                    tagline="Elektronische Musik",
                ),
                _broncos_card(
                    href="/event/big-honey",
                    start="2026-02-15T20:00:00+00:00",
                    title="Guest Night",
                    tagline="Mit Big Honey",
                ),
                _broncos_card(
                    href=None, start="2026-01-23T20:00:00+01:00", title="No Link"
                ),
                _broncos_card(href="/event/no-time", start=None, title="No Time"),
                _broncos_card(
                    href="/event/no-title",
                    start="2026-01-23T20:00:00+01:00",
                    title=None,
                ),
                _broncos_card(
                    href="/event/bad-date", start="2026-13-45", title="Bad Date"
                ),
            ],
        )

        assert [
            (e.title, e.date.hour, e.metadata["genre"], e.metadata["genre_source"])
            for e in events
        ] == [
            ("Test Band", 20, "Electronic", "stadtkind_tagline"),
            # UTC converted to Berlin; descriptive billing is not a genre.
            ("Guest Night", 21, "", ""),
        ]
        band = events[0]
        assert band.venue == "Broncos"
        assert band.category == "radar"
        assert (
            band.url == "https://www.stadtkind-kalender.de/event/test?date=2026-01-23"
        )
        assert band.metadata["time"] == "20:00"
        assert band.metadata["address"] == "Schwarzer Bär 7, 30449 Hannover"

    def test_stops_at_max_events(self, local_site: LocalSite) -> None:
        cards = [
            _broncos_card(
                href=f"/event/{i}",
                start=f"2026-01-{(i % 28) + 1:02d}T20:00:00+01:00",
                title=f"Event {i}",
            )
            for i in range(50)
        ]

        assert len(self._fetch(local_site, cards)) == BroncosSource.max_events == 40


def _ics(*events: list[str]) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//EN"]
    for event in events:
        lines += ["BEGIN:VEVENT", *event, "END:VEVENT"]
    return "\n".join([*lines, "END:VCALENDAR"])


class TestHCVenues:
    """Capitol and Swiss Life Hall: one class, two sources (#160)."""

    def test_both_captured_listings_stay_separate_sources(
        self, local_site: LocalSite
    ) -> None:
        capitol = (FIXTURES / "capitol_listing.html").read_text(encoding="utf-8")
        hall = (FIXTURES / "swiss_life_hall_listing.html").read_text(encoding="utf-8")
        # One unreadable card counts against its own venue only.
        broken = '<a class="hc-card-link-wrapper" title="Ohne Datum"></a>'
        local_site.pages["/capitol/events/"] = (200, capitol)
        local_site.pages["/hall/events/"] = (200, hall + broken)

        class LocalCapitol(CapitolSource):
            BASE_URL = f"{local_site.url}/capitol"

        class LocalHall(SwissLifeHallSource):
            BASE_URL = f"{local_site.url}/hall"

        data = fetch_all_events(
            sources={"capitol_hannover": LocalCapitol, "swiss_life_hall": LocalHall},
            now=datetime(2027, 1, 15, 12, 0, tzinfo=BERLIN_TZ),
        )

        assert [(e.venue, e.title, e.date) for e in data["big_events_radar"]] == [
            (
                "Swiss Life Hall",
                "Özcan Cosar",
                datetime(2027, 1, 16, 20, 0, tzinfo=BERLIN_TZ),
            ),
            (
                "Capitol Hannover",
                "LaFee",
                datetime(2027, 1, 28, 19, 30, tzinfo=BERLIN_TZ),
            ),
            (
                "Swiss Life Hall",
                "Der Nussknacker",
                datetime(2027, 1, 28, 19, 30, tzinfo=BERLIN_TZ),
            ),
        ]
        capitol_outcome, hall_outcome = data["source_outcomes"]
        assert (capitol_outcome.source, capitol_outcome.items) == (
            "capitol_hannover",
            ItemCounts(3),
        )
        assert hall_outcome.source == "swiss_life_hall"
        assert hall_outcome.items is not None
        assert (hall_outcome.items.candidates, hall_outcome.items.malformed) == (4, 1)

    @pytest.mark.parametrize(
        ("source", "fixture", "address", "expected"),
        [
            (
                CapitolSource,
                "capitol_listing.html",
                "Schwarzer Bär 2, 30449 Hannover",
                [
                    ("Forever Young \u2013 Das Original", "2026-12-26 21:00", None),
                    ("The Jetlags", "2027-01-13 20:00", None),
                    ("LaFee", "2027-01-28 19:30", "sold_out"),
                ],
            ),
            (
                SwissLifeHallSource,
                "swiss_life_hall_listing.html",
                "Ferdinand-Wilhelm-Fricke-Weg 8, 30169 Hannover",
                [
                    ("Özcan Cosar", "2027-01-16 20:00", None),
                    ("Der Nussknacker", "2027-01-28 19:30", None),
                    ("Riverdance", "2027-02-06 20:00", None),
                ],
            ),
        ],
    )
    def test_captured_cards(
        self,
        source: type[HCVenueSource],
        fixture: str,
        address: str,
        expected: list[tuple[str, str, str | None]],
    ) -> None:
        assert get_all_sources()[source.source_key] is source
        events = source()._parse_events(_soup(fixture))

        assert [
            (e.title, f"{e.date:%Y-%m-%d %H:%M}", e.metadata.get("status"))
            for e in events
        ] == expected
        for event in events:
            assert event.venue == source.source_name
            assert event.url.startswith(f"{source.BASE_URL}/events/")
            assert str(event.metadata["image_url"]).startswith(source.BASE_URL)
            assert event.metadata["address"] == address
            assert event.metadata["time_confidence"] == CONFIRMED_TIME

    def test_a_card_without_the_time_attribute_keeps_its_visible_day(self) -> None:
        card = BeautifulSoup(
            '<a class="hc-card-link-wrapper" title="Show" href="/events/show/">'
            "<time><text>AB</text><text>13</text><text>MRZ</text><text>2027</text>"
            "</time></a>",
            "html.parser",
        )

        (event,) = CapitolSource()._parse_events(card)

        assert event.date.date() == date(2027, 3, 13)
        assert get_display_time(event) is None
        assert event.url == "https://www.capitol-hannover.de/events/show/"


class TestKulturpalastLinden:
    @staticmethod
    def _fetch(local_site: LocalSite, ics: str) -> list:
        local_site.pages["/events/?ical=1"] = (200, ics)

        class LocalKulturpalast(KulturpalastLindenSource):
            ICAL_URL = f"{local_site.url}/events/?ical=1"

        return LocalKulturpalast().fetch(now=NOW)

    def test_parses_feed_and_repairs_or_drops_broken_entries(
        self, local_site: LocalSite
    ) -> None:
        events = self._fetch(
            local_site,
            _ics(
                [
                    "DTSTART:20260130T200000",
                    "SUMMARY:Later Event",
                ],
                [
                    "DTSTART;TZID=Europe/Berlin:20260124T200000",
                    "DTEND;TZID=Europe/Berlin:20260124T230000",
                    "SUMMARY:Test Event",
                    "DESCRIPTION:Line 1\\nLine 2",
                    "URL:https://example.com/event",
                ],
                # Ends "before" it starts on the same date: a cross-midnight
                # party the feed writes wrongly. Must be repaired, not lost.
                [
                    "DTSTART:20260125T220000",
                    "DTEND:20260125T020000",
                    "SUMMARY:Late Night Party",
                    f"DESCRIPTION:{LONG_DESCRIPTION}",
                ],
                # Ends on an earlier day: unrecoverable, dropped alone.
                [
                    "DTSTART:20260126T220000",
                    "DTEND:20260125T020000",
                    "SUMMARY:Invalid Event",
                ],
                ["DTSTART:20260127T200000", "SUMMARY:"],
                ["DTSTART;VALUE=DATE:20260128", "SUMMARY:All Day Event"],
            ),
        )

        assert [e.title for e in events] == [
            "Test Event",
            "Late Night Party",
            "All Day Event",
            "Later Event",
        ]
        test_event, party, all_day, later = events
        assert test_event.url == "https://example.com/event"
        assert test_event.venue == "Kulturpalast Linden"
        assert test_event.metadata["description"] == "Line 1"
        assert test_event.metadata["time"] == "20:00"
        assert party.metadata["description"].endswith("ebenfalls…")
        assert all_day.date.date().isoformat() == "2026-01-28"
        assert later.url == "https://kulturpalast-hannover.de/events/"

    def test_malformed_feed_yields_nothing(self, local_site: LocalSite) -> None:
        assert self._fetch(local_site, "not valid ics data at all") == []


class TestWeltspiele:
    def test_fetch_reads_event_pages_and_falls_back_without_them(
        self, local_site: LocalSite
    ) -> None:
        local_site.pages["/programm/"] = (
            200,
            """
            <div class="program-month">
              <div class="program-month-title">Januar</div>
              <a href="/event/confirmed"><li class="program-event">
                <div class="program-event-header"><span class="in-brackets">Fr 23</span></div>
                <span class="program-event-tag">Party</span>
                <div class="underline underline-rich-text-box">Support Act</div>
                <div class="underline">Listing Title</div>
                <div class="program-event-place">
                  <span class="underline-rich-text-box">DJ One</span>
                  <span class="underline-rich-text-box">DJ Two</span>
                </div>
              </li></a>
              <a href="/event/no-time"><li class="program-event">
                <div class="program-event-header"><span class="in-brackets">Sa 24</span></div>
                <span class="program-event-tag">Club</span>
                <div class="underline">No Time</div>
              </li></a>
              <a href="/event/broken"><li class="program-event">
                <div class="program-event-header"><span class="in-brackets">So 25</span></div>
                <div class="underline">Broken Page</div>
              </li></a>
              <li class="program-event">
                <div class="program-event-header"><span class="in-brackets">Mo 26</span></div>
                <div class="underline">Orphan Event</div>
              </li>
            </div>
            """,
        )
        local_site.pages["/event/confirmed"] = (
            200,
            '<h1 class="event-title">Page Title</h1>'
            '<div class="show-date">Fr 23 Januar 23:30-06:00</div>',
        )
        local_site.pages["/event/no-time"] = (200, "<p>No show-date here</p>")

        class LocalWeltspiele(WeltspieleSource):
            PROGRAM_URL = f"{local_site.url}/programm/"
            BASE_URL = local_site.url

        events = LocalWeltspiele().fetch(now=NOW)

        assert [(e.title, e.date.date(), get_display_time(e)) for e in events] == [
            ("Page Title", date(2027, 1, 23), "23:30"),
            ("No Time", date(2027, 1, 24), None),
            ("Broken Page", date(2027, 1, 25), None),
        ]
        confirmed, no_time, broken = events
        assert confirmed.metadata["time_confidence"] == CONFIRMED_TIME
        assert confirmed.metadata["subtitle"] == "DJ One DJ Two"
        assert confirmed.metadata["event_type"] == "Party"
        assert no_time.metadata["time_confidence"] == FALLBACK_TIME
        assert no_time.url == f"{local_site.url}/event/no-time"
        assert broken.url == LocalWeltspiele.PROGRAM_URL
        assert broken.metadata["event_type"] == "club"


class TestPunkrockKonzerte:
    def test_skips_lux_and_past_gigs_but_keeps_tonight(self) -> None:
        def gig(date_box: str, venue: str, title: str) -> str:
            return f"""
            <div class="row bg_gig result" itemscope itemtype="http://schema.org/Event">
              <div class="dateBox">{date_box}</div>
              <span itemprop="location" itemscope itemtype="http://schema.org/MusicVenue">
                <span itemprop="address">Hannover</span> - <span itemprop="name">{venue}</span>
              </span>
              <span class="b" itemprop="name">{title}</span>
              <div class="lnkBtn"><a class="info" href="https://example.com/event"></a></div>
            </div>
            """

        html = "".join(
            [
                # LUX is covered by its first-party source.
                gig(
                    '22.01.2099 <meta itemprop="startDate" content="2099-01-22" />',
                    "LUX",
                    "Test Band",
                ),
                gig("23.02.2099", "Bei Chez Heinz", "Another Band"),
                gig(
                    '01.01.2000 <meta itemprop="startDate" content="2000-01-01" />',
                    "Faust",
                    "Past Band",
                ),
                # Date only: its sorting time must not expire it at 20:01.
                gig(
                    '11.10.2026 <meta itemprop="startDate" content="2026-10-11" />',
                    "Stumpf",
                    "Tonight Band",
                ),
            ]
        )

        events = PunkrockKonzerteSource()._parse_events(
            BeautifulSoup(html, "html.parser"),
            datetime(2026, 10, 11, 20, 1, tzinfo=BERLIN_TZ),
        )

        assert [(e.title, e.venue) for e in events] == [
            ("Another Band", "Bei Chez Heinz"),
            ("Tonight Band", PunkrockKonzerteSource.STUMPF_VENUE),
        ]
        assert events[0].metadata["address"] == "Hannover"
        assert get_display_time(events[0]) is None

    @pytest.mark.parametrize(
        ("fixture", "titles", "venue", "address"),
        [
            (
                "stumpf_event.html",
                ["Fearskaper"],
                PunkrockKonzerteSource.STUMPF_VENUE,
                PunkrockKonzerteSource.STUMPF_ADDRESS,
            ),
            (
                "sv_arminia_events.html",
                ["Labasheeda + die ueblichen", "Muck And The Mires"],
                PunkrockKonzerteSource.ARMINIA_VENUE,
                PunkrockKonzerteSource.ARMINIA_ADDRESS,
            ),
        ],
    )
    def test_venue_aliases_get_the_official_name_and_address(
        self, fixture: str, titles: list[str], venue: str, address: str
    ) -> None:
        events = PunkrockKonzerteSource()._parse_events(_soup(fixture), NOW)

        assert [e.title for e in events] == titles
        assert {e.venue for e in events} == {venue}
        assert {e.metadata["address"] for e in events} == {address}

    def test_kulturpalast_detail_page_start_time(self) -> None:
        result = PunkrockKonzerteSource()._parse_kulturpalast_start(
            '<script type="application/ld+json">'
            '[{"@type":"Event","startDate":"2026-07-07T20:00:00+02:00"}]'
            "</script>"
        )

        assert result == EventStart(date(2026, 7, 7), Clock(20, 0))


def test_lux_captured_programme() -> None:
    events = LuxSource()._parse_events(_soup("lux_programme.html"), NOW)

    # Unresolved, past and malformed entries are dropped. A cancelled card
    # stays, labelled, so a programme that lists it learns of it (#134).
    assert [event.title for event in events] == [
        "DRIVEN BY CLOCKWORK /W SUMMER GLOOM",
        "PON DE BEATS X RAMUNE RAVE",
        "TRAUMATIN",
        "MICHÈL VON WUSSOW",
        "MC BOMBER",
        "JANUARY FUTURE",
    ]
    concert, club_night, cancelled, postponed, sold_out, future = events

    # "++ VERLEGT AUF 13.04.2027 ++": the original date stays, labelled.
    assert postponed.metadata["status"] == "postponed"
    assert postponed.date.date() == datetime(2026, 10, 13, tzinfo=BERLIN_TZ).date()
    assert postponed.metadata["time_confidence"] == FALLBACK_TIME

    # The notice is outside the title ("++ ABGESAGT ++") and the card has no
    # start time; its date and URL still identify the performance.
    assert cancelled.metadata["status"] == "cancelled"
    assert cancelled.url.endswith("/konzerte/traumatin/")
    assert cancelled.date.date() == datetime(2026, 9, 4, tzinfo=BERLIN_TZ).date()
    assert cancelled.metadata["time_confidence"] == FALLBACK_TIME

    assert concert.date == datetime(2026, 8, 14, 20, 0, tzinfo=BERLIN_TZ)
    assert concert.url.endswith("/konzerte/driven-by-clockwork-w-summer-gloom/")
    assert concert.venue == "LUX"
    assert concert.metadata["time_confidence"] == CONFIRMED_TIME
    assert concert.metadata["event_type"] == "concert"
    # No sold-out notice is not evidence of availability (#134).
    assert "status" not in concert.metadata
    assert concert.metadata["genre"] == "Punk / Hardcore"
    assert concert.metadata["genre_source"] == "programme_description"
    assert concert.metadata["price"] == "16 € zzgl. Geb."
    assert concert.metadata["address"] == "Schwarzer Bär 2, 30449 Hannover"
    assert concert.metadata["image_url"].endswith("/driven.jpg")

    assert club_night.date == datetime(2026, 8, 22, 22, 0, tzinfo=BERLIN_TZ)
    assert club_night.metadata["event_type"] == "party"
    assert "genre" not in club_night.metadata

    assert sold_out.metadata["status"] == "sold_out"
    assert "price" not in sold_out.metadata

    # January is next year's January.
    assert future.date == datetime(2027, 1, 21, 20, 30, tzinfo=BERLIN_TZ)
    assert future.metadata["genre"] == "Rock"


@pytest.mark.parametrize(
    ("now", "listed"),
    [
        (datetime(2026, 9, 4, 0, 0, tzinfo=BERLIN_TZ), True),
        (datetime(2026, 9, 4, 19, 59, tzinfo=BERLIN_TZ), True),
        # A card without a start time only sorts at 20:00.
        (datetime(2026, 9, 4, 20, 1, tzinfo=BERLIN_TZ), True),
        (datetime(2026, 9, 4, 23, 59, tzinfo=BERLIN_TZ), True),
        (datetime(2026, 9, 5, 0, 0, tzinfo=BERLIN_TZ), False),
    ],
)
def test_lux_date_only_card_lasts_its_whole_day(now: datetime, listed: bool) -> None:
    """The cancelled TRAUMATIN card (Fr. 04.09.) has no start time (#165 review)."""
    events = LuxSource()._parse_events(_soup("lux_programme.html"), now)
    card = [event for event in events if event.title == "TRAUMATIN"]
    in_window = [event for event in card if event.is_within_next_days(14, now=now)]
    assert bool(in_window) is listed
    if listed:
        assert card[0].date.date() == now.date()


class TestPlatzprojekt:
    def test_captured_payload(self) -> None:
        source = PlatzprojektSource()
        payload = json.loads(
            (FIXTURES / "platzprojekt_events.json").read_text(encoding="utf-8")
        )

        events = source._parse_payload(payload, now=NOW)

        assert [event.title for event in events] == [
            "PLATZkino – heute mit „Parasite“",  # noqa: RUF001
            "Blaue Zone Sommercamp",
            "Offenes Krökeln",
            "FÄLLT AUS! Kickboxen",
        ]
        timed, all_day, default_venue, cancelled = events
        # Kept and labelled rather than dropped (#134).
        assert cancelled.metadata["status"] == "cancelled"
        assert "status" not in timed.metadata

        assert timed.date == datetime(2026, 7, 28, 20, 0, tzinfo=BERLIN_TZ)
        assert timed.venue == "OSCO – OpenSpace"  # noqa: RUF001
        assert timed.category == "radar"
        assert timed.metadata == {
            "time": "20:00",
            "time_confidence": CONFIRMED_TIME,
            "end_time": "23:00",
            "event_type": "event",
            "subtitle": "Jeden vierten Dienstag findet das PLATZkino statt.",
            "description": "Jeden vierten Dienstag findet das PLATZkino statt.",
            "image_url": (
                "https://platzprojekt.de/wp-content/uploads/2026/07/platzkino.jpg"
            ),
            "address": "Fössestr. 103, 30453 Hannover",
            "price": "5 €",
            "source_name": "PLATZprojekt",
        }

        assert all_day.date.date() == date(2026, 7, 30)
        assert all_day.metadata["time_confidence"] == FALLBACK_TIME
        assert all_day.metadata["end_time"] == ""

        assert default_venue.venue == source.source_name
        assert default_venue.metadata["address"] == source.ADDRESS

    @pytest.mark.parametrize("payload", [[], {"events": "invalid"}])
    def test_malformed_payload_yields_nothing(self, payload: object) -> None:
        assert PlatzprojektSource()._parse_payload(payload, now=NOW) == []


def test_pavillon_labels_cancelled_and_postponed_cards() -> None:
    """Synthetic cards in Pavillon's text layout; the notice is outside the title."""
    html = "".join(
        f'<div class="event"><span>{day}</span><span>{date}</span>'
        f'<span>{time} Uhr</span><a href="/event/details/{number}">{title}</a>'
        f"<span>Konzert</span><span>{notice}</span></div>"
        for number, (day, date, time, title, notice) in enumerate(
            [
                ("Sa", "12.12.2026", "20:00", "Erste Band", "Tickets"),
                ("So", "13.12.2026", "19:00", "Zweite Band", "Entfällt"),
                ("Mo", "14.12.2026", "20:00", "Dritte Band", "Wird verschoben"),
            ]
        )
    )
    events = PavillonSource()._parse_events(BeautifulSoup(html, "html.parser"))
    assert [(e.title, e.metadata.get("status")) for e in events] == [
        ("Erste Band", None),
        ("Zweite Band", "cancelled"),
        ("Dritte Band", "postponed"),
    ]


def test_hannover_96_captured_calendar() -> None:
    source = Hannover96Source()
    calendar = (FIXTURES / "hannover_96_matches.ics").read_text(encoding="utf-8")

    events = source._parse_calendar(calendar, NOW)

    # Only future public home matches with a kickoff.
    assert [event.title for event in events] == [
        "Hannover 96 vs. VfL Wolfsburg",
        "Hannover 96 vs. Phönix Lübeck",
    ]
    league_match, friendly = events

    assert league_match.date == datetime(2026, 8, 16, 13, 30, tzinfo=BERLIN_TZ)
    assert league_match.venue == "Heinz von Heiden Arena"
    assert league_match.category == "radar"
    assert league_match.url == source.SCHEDULE_URL
    assert league_match.metadata == {
        "time": "13:30",
        "time_confidence": CONFIRMED_TIME,
        "event_type": "sport",
        "competition": "2. Bundesliga",
        "opponent": "VfL Wolfsburg",
        "address": source.ARENA_ADDRESS,
    }

    assert friendly.date == datetime(2026, 8, 18, 18, 0, tzinfo=BERLIN_TZ)
    assert friendly.venue == "Eilenriedestadion"
    assert friendly.metadata["competition"] == "Testspiel"
    assert "address" not in friendly.metadata

    assert source._expand_opponent("XYZ") == "XYZ"


@pytest.mark.parametrize(
    ("lines", "expected_start", "expected_time", "confidence"),
    [
        (["Beginn: 19:30 Uhr"], (2, 19, 30), "19:30", CONFIRMED_TIME),
        (["Einlass / Beginn: 14 Uhr"], (2, 14, 0), "14:00", CONFIRMED_TIME),
        # Label and hour split across lines.
        (["Einlass / Beginn:", "23 Uhr"], (2, 23, 0), "23:00", CONFIRMED_TIME),
        # "24 Uhr" stays on its own day and sorts after every evening show.
        (["Einlass / Beginn: 24 Uhr"], (2, 23, 59), "24:00", CONFIRMED_TIME),
        # No start time, or only the doors: the day stays, without an hour.
        (["Eintritt frei"], (2, 20, 0), None, FALLBACK_TIME),
        (["Einlass: 19 Uhr"], (2, 20, 0), None, FALLBACK_TIME),
    ],
)
def test_faust_start_times(
    lines: list[str],
    expected_start: tuple[int, int, int],
    expected_time: str | None,
    confidence: str,
) -> None:
    spans = "".join(f"<span>{line}</span>" for line in lines)
    link = BeautifulSoup(
        '<a href="/veranstaltungen/oktober/021026-puro-barrio.html">'
        f"<span>Fr, 02.10.26</span><span>Puro Barrio</span>{spans}</a>",
        "html.parser",
    ).a
    assert link is not None

    event = FaustSource()._parse_event(link, event_type="party")

    assert event is not None
    assert event.title == "Puro Barrio"
    assert (event.date.day, event.date.hour, event.date.minute) == expected_start
    assert get_display_time(event) == expected_time
    assert event.metadata["time_confidence"] == confidence


def test_erhardt_date_only_event_lasts_its_whole_day() -> None:
    """Without a formatted time the Wix start is a placeholder, not a start."""
    now = datetime(2026, 10, 11, 20, 1, tzinfo=BERLIN_TZ)

    def parse(start: str, formatted: str | None) -> Event | None:
        scheduling: dict[str, object] = {"config": {"startDate": start}}
        if formatted:
            scheduling["startTimeFormatted"] = formatted
        return ErhardtCafeSource()._parse_wix_event(
            {"title": "Lesung", "scheduling": scheduling}, now
        )

    tonight = parse("2026-10-11T08:00:00.000Z", None)
    assert tonight is not None
    assert tonight.metadata["time_confidence"] == FALLBACK_TIME
    assert parse("2026-10-11T17:00:00.000Z", "19:00") is None
    assert parse("2026-10-10T08:00:00.000Z", None) is None


class TestGlocksee:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, "concert"),
            ("", "concert"),
            ("Konzert", "concert"),
            (" KONZERT ", "concert"),
            ("party", "party"),
        ],
    )
    def test_event_type(self, raw: object, expected: str) -> None:
        now = datetime.now(BERLIN_TZ)
        data: dict[str, object] = {
            "title": [{"text": "Test Show"}],
            "datetime": (now + timedelta(days=3)).isoformat(),
        }
        if raw is not None:
            data["event_type"] = raw

        event = GlockseeSource()._parse_event({"uid": "x", "data": data}, now)

        assert event is not None
        assert event.metadata["event_type"] == expected

    def test_a_show_without_band_names_is_kept(self) -> None:
        """Parties list one band whose name is null; it cost the whole show."""
        data = {
            "title": [{"text": "NYE"}],
            "datetime": "2026-12-31T22:00:00+0000",
            "bands": [
                {"name": None, "role": "Main"},
                {"name": "DJ Test", "role": "Support"},
            ],
        }

        event = GlockseeSource()._parse_event({"uid": "x", "data": data}, NOW)

        assert event is not None
        assert event.metadata["support"] == "DJ Test (Support)"

    @pytest.mark.parametrize(
        ("info", "clock"),
        [
            (["Einlass 20.00 Uhr", "Beginn 21.15 Uhr!", "Eintritt frei"], (21, 15)),
            (["Einlass 19 Uhr", "Beginn 20 Uhr"], (20, 0)),
            (["Einlass 19.00", "Beginn 20.00", "VVK 30,00 (+ VVK-Gebühren)"], (20, 0)),
            (["Ab 23 Uhr", "VVK 13,61€", "AK 15€", "ab 18 Jahren"], (23, 0)),
            (["Eintritt frei für Besucher", "AK 6€", "Ab ca 22:30"], (22, 30)),
            (["23:59", "VVK 20€ - 25€"], (23, 59)),
            (["Dieser Termin ist abgesagt."], None),
            ([None], None),
        ],
    )
    def test_start_comes_from_the_info_lines_not_the_cms_clock(
        self, info: list[str | None], clock: tuple[int, int] | None
    ) -> None:
        """Live rows. The CMS time is when the editor picked the day: it had
        New Year's Eve starting at 12:42."""
        start = GlockseeSource()._parse_start(
            {
                "datetime": "2026-12-31T11:42:00+0000",
                "info_list": [{"info": line} for line in info],
            }
        )

        assert start == EventStart(date(2026, 12, 31), Clock(*clock) if clock else None)

    def test_a_show_is_listed_until_it_starts_or_its_day_ends(self) -> None:
        now = datetime(2026, 10, 11, 20, 1, tzinfo=BERLIN_TZ)

        def parse(when: str, info: str = "") -> Event | None:
            data = {
                "title": [{"text": "Test Show"}],
                "datetime": when,
                "info_list": [{"info": info}],
            }
            return GlockseeSource()._parse_event({"uid": "x", "data": data}, now)

        tonight = parse("2026-10-11T00:00:00+02:00")
        assert tonight is not None
        assert tonight.date.date() == now.date()
        assert get_display_time(tonight) is None
        assert parse("2026-10-11T12:42:00+02:00", "Beginn 21 Uhr") is not None
        assert parse("2026-10-11T12:42:00+02:00", "Beginn 19 Uhr") is None
        assert parse("2026-10-10T00:00:00+02:00") is None


def test_a_remote_page_count_cannot_make_a_fetch_endless(
    local_site: LocalSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API's own page count is capped; stopping there reads as partial (#149)."""
    from boringhannover.sources import base

    monkeypatch.setattr(base, "MAX_REMOTE_PAGES", 3)
    tomorrow = datetime.now(BERLIN_TZ) + timedelta(days=1)
    local_site.pages["/events"] = (
        200,
        json.dumps(
            {
                "total_pages": 1_000_000,
                "events": [
                    {
                        "status": "publish",
                        "title": "Offenes Krökeln",
                        "url": "https://platzprojekt.de/programm/kroekeln/",
                        "start_date": f"{tomorrow:%Y-%m-%d} 20:00:00",
                    }
                ],
            }
        ),
    )

    class LocalPlatzprojekt(PlatzprojektSource):
        API_URL = f"{local_site.url}/events"

    data = fetch_all_events(sources={"platzprojekt": LocalPlatzprojekt})

    reason = "calendar stopped at the 3 page limit"
    assert len(local_site.requests) == 3
    assert data["source_outcomes"] == [
        SourceOutcome.partial(
            "platzprojekt", "fetch", 3, reason, ItemCounts(3, incomplete=reason)
        )
    ]
