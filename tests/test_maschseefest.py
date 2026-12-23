"""Tests for the seasonal Maschseefest programme source."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest

from boringhannover.constants import BERLIN_TZ
from boringhannover.event_time import CONFIRMED_TIME
from boringhannover.exporters import export_web_json
from boringhannover.models import Event
from boringhannover.seasons import Season
from boringhannover.sources import base
from boringhannover.sources.base import create_http_client
from boringhannover.sources.festivals.maschseefest import MaschseefestSource


if TYPE_CHECKING:
    from conftest import LocalSite


FIXTURES = Path(__file__).parent / "fixtures"
NP_DETAIL_PATH = "/veranstaltungen/np-sommerfestival-10/"
# Both fixture dates (31 Jul, 9 Aug) fall inside the 14-day horizon.
IN_SEASON = datetime(2026, 7, 27, 10, 0, tzinfo=BERLIN_TZ)


@pytest.mark.parametrize(
    ("season", "first", "last"),
    [
        ("maschseefest-2026", date(2026, 7, 8), date(2026, 8, 9)),
        ("maschseefest-2027", date(2027, 7, 14), date(2027, 8, 15)),
    ],
)
def test_source_is_active_only_near_a_season(
    season: str, first: date, last: date
) -> None:
    source = MaschseefestSource()

    assert source._is_active(first)
    assert source._is_active(last)
    assert not source._is_active(first - timedelta(days=1))
    assert not source._is_active(last + timedelta(days=1))
    assert source._occasion_id(last) == season
    assert source._occasion_id(last + timedelta(days=1)) == ""


def test_off_season_run_publishes_the_rest_without_the_festival(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """On 25 November 2026 the finished season is a normal state."""
    now = datetime(2026, 11, 25, 10, 0, tzinfo=BERLIN_TZ)
    concert = Event(
        title="Advent Jazz",
        date=datetime(2026, 11, 26, 20, 0, tzinfo=BERLIN_TZ),
        venue="Pavillon",
        url="https://example.com/jazz",
        category="radar",
    )

    with caplog.at_level("INFO"):
        # No request is made: an unreachable site cannot fail an idle source.
        assert MaschseefestSource().fetch(now=now) == []
    export_web_json(
        [],
        [concert],
        tmp_path,
        48,
        2026,
        occasion_definitions=MaschseefestSource.occasions,
        generated_at=now,
    )

    published = json.loads((tmp_path / "web_events.json").read_text("utf-8"))
    assert published["occasions"] == []
    assert [item["title"] for item in published["concerts"]] == ["Advent Jazz"]
    assert "between seasons" in caplog.text
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_missing_next_edition_is_only_a_reminder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    after_all = MaschseefestSource.occasions[-1].end_date + timedelta(days=1)
    now = datetime.combine(after_all, time(10), BERLIN_TZ)

    assert MaschseefestSource().fetch(now=now) == []
    assert "data/seasons.toml" in caplog.text


@pytest.mark.parametrize(
    "broken",
    [
        {"evidence": ""},
        {"start": datetime(2028, 7, 26, tzinfo=BERLIN_TZ)},
        {"end": date(2028, 7, 1)},
    ],
)
def test_an_edition_needs_sourced_dates(broken: dict[str, object]) -> None:
    edition: dict[str, object] = {
        "id": "maschseefest-2028",
        "start": date(2028, 7, 26),
        "end": date(2028, 8, 13),
        "daily": True,
        "evidence": "https://www.hannover.de/",
    }
    Season(**edition)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="maschseefest-2028"):
        Season(**{**edition, **broken})  # type: ignore[arg-type]


def test_parse_inventory_keeps_only_canonical_event_links() -> None:
    source = MaschseefestSource()
    payload = json.loads(
        (FIXTURES / "maschseefest_inventory.json").read_text(encoding="utf-8")
    )

    inventory = source._parse_inventory(payload)

    assert inventory == {
        "https://www.maschseefest.de/veranstaltungen/country-night-mit-sascha-salvati/": (
            "Country Night mit Sascha Salvati"
        ),
        "https://www.maschseefest.de/veranstaltungen/np-sommerfestival-10/": (
            "NP-Sommerfestival"
        ),
    }


class _ToLocalSite(httpx.BaseTransport):
    """Send every request, canonical maschseefest.de URLs included, to the local site."""

    def __init__(self, url: str) -> None:
        self._target = httpx.URL(url)
        self._http = httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(
            scheme=self._target.scheme,
            host=self._target.host,
            port=self._target.port,
        )
        return self._http.handle_request(request)

    def close(self) -> None:
        self._http.close()


def _programme_events(local_site: LocalSite, now: datetime) -> list[Event]:
    """Run the programme stage against the local site with the inventory fixture."""
    local_site.pages["/veranstaltungen/"] = (
        200,
        (FIXTURES / "maschseefest_programme.html").read_text(encoding="utf-8"),
    )
    source = MaschseefestSource()
    inventory = source._parse_inventory(
        json.loads(
            (FIXTURES / "maschseefest_inventory.json").read_text(encoding="utf-8")
        )
    )
    with httpx.Client(transport=_ToLocalSite(local_site.url)) as client:
        return source._fetch_programme(client, inventory, now)


def test_programme_enriches_only_incomplete_cards_from_their_detail_pages(
    local_site: LocalSite,
) -> None:
    local_site.pages[NP_DETAIL_PATH] = (
        200,
        (FIXTURES / "maschseefest_detail.html").read_text(encoding="utf-8"),
    )

    events = _programme_events(local_site, IN_SEASON)

    # The card missing from the REST inventory is not published.
    assert [event.title for event in events] == [
        "Country Night mit Sascha Salvati",
        "NP-Sommerfestival",
    ]
    country, festival = events

    assert country.date == datetime(2026, 7, 31, 21, 0, tzinfo=BERLIN_TZ)
    assert country.venue == "Maschsee-Bühne"
    assert country.metadata["time_confidence"] == CONFIRMED_TIME
    assert country.metadata["end_time"] == "23:00"
    assert country.metadata["description"].startswith("Country-Star")
    assert country.metadata["image_url"].endswith("/country.jpg")

    assert festival.date == datetime(2026, 8, 9, 16, 0, tzinfo=BERLIN_TZ)
    assert festival.venue == "Maschsee-Bühne"
    assert festival.category == "radar"
    assert festival.metadata["time"] == "16:00"
    assert festival.metadata["time_confidence"] == CONFIRMED_TIME
    assert festival.metadata["event_type"] == "festival"
    assert festival.metadata["occasion_id"] == "maschseefest-2026"
    assert festival.metadata["programme_category"] == "Music"
    assert festival.metadata["end_time"] == "22:00"
    assert festival.metadata["subtitle"] == "Das NP-Sommerfestival am Nordufer."
    assert festival.metadata["image_url"].endswith("/sommerfestival.jpg")

    # A complete card costs the site no extra request.
    detail_requests = [
        path
        for path in local_site.requests
        if not path.startswith("/veranstaltungen/?")
    ]
    assert detail_requests == [NP_DETAIL_PATH]


def test_failed_detail_page_keeps_the_card_without_inventing_a_start_time(
    local_site: LocalSite,
) -> None:
    # The detail page is not served, so enrichment fails with a 404.
    events = _programme_events(local_site, IN_SEASON)

    festival = next(event for event in events if event.title == "NP-Sommerfestival")
    assert festival.date.date() == date(2026, 8, 9)
    assert festival.venue == "Maschseefest"
    assert festival.metadata["time_confidence"] == "fallback"
    assert NP_DETAIL_PATH in local_site.requests


def test_programme_keeps_a_late_event_on_the_last_day_of_the_window(
    local_site: LocalSite,
) -> None:
    """A 21:00 concert on day 14 is in for a run at 10:00 on day 0 (#45)."""
    local_site.pages["/veranstaltungen/"] = (
        200,
        (FIXTURES / "maschseefest_programme.html").read_text(encoding="utf-8"),
    )

    class LocalMaschseefest(MaschseefestSource):
        PROGRAMME_URL = f"{local_site.url}/veranstaltungen/"

    inventory = {
        "https://www.maschseefest.de/veranstaltungen/country-night-mit-sascha-salvati/": (
            "Country Night mit Sascha Salvati"
        ),
        "https://www.maschseefest.de/veranstaltungen/np-sommerfestival-10/": (
            "NP-Sommerfestival"
        ),
    }
    now = datetime(2026, 7, 17, 10, 0, tzinfo=BERLIN_TZ)
    with create_http_client() as client:
        events = LocalMaschseefest()._fetch_programme(client, inventory, now)

    # NP-Sommerfestival (9 Aug) is beyond the window.
    assert [(event.title, event.date) for event in events] == [
        (
            "Country Night mit Sascha Salvati",
            datetime(2026, 7, 31, 21, 0, tzinfo=BERLIN_TZ),
        )
    ]


def test_remote_page_counts_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither the REST header nor the programme grid decides how far we page."""
    monkeypatch.setattr(base, "MAX_REMOTE_PAGES", 3)
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path.startswith("/wp-json/"):
            return httpx.Response(200, json=[], headers={"X-WP-TotalPages": "1000000"})
        return httpx.Response(
            200,
            text='<div class="jet-listing-grid__items" data-pages="1000000"></div>',
        )

    source = MaschseefestSource()
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        inventory = source._fetch_inventory(client)
        source._fetch_programme(client, inventory, IN_SEASON)

    assert len(requests) == 6
    assert source.items is not None
    assert source.items.shortfall() == (
        "inventory stopped at the 3 page limit; programme stopped at the 3 page limit"
    )
