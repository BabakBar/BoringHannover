"""Scrape -> aggregate -> export -> production Astro build, on today's dates.

Sources fetch from a localhost server, so the whole pipeline runs its real
code without the network. Needs the frontend dependencies (`bun install` in
web/); CI installs them in the frontend job.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from bs4 import BeautifulSoup
from ics import Calendar

from boringhannover.aggregator import fetch_all_events
from boringhannover.constants import BERLIN_TZ
from boringhannover.deadlines import occasion_deadlines
from boringhannover.exporters import export_web_json
from boringhannover.github_sync import carry_forward_occasions
from boringhannover.models import Event
from boringhannover.occasions import OccasionDefinition, Occurrence, Place
from boringhannover.sanitize import MAX_VENUE_LENGTH, to_plain_text
from boringhannover.sources.cinema.astor import AstorSource
from boringhannover.sources.concerts.kulturpalast_linden import (
    KulturpalastLindenSource,
)
from boringhannover.sources.concerts.lux import LuxSource
from boringhannover.sources.concerts.zag_arena import ZAGArenaSource
from boringhannover.sources.festivals.hannover_calendar import (
    HannoverFestivalCalendarSource,
)
from conftest import serve_christmas_calendar, serve_github_publication


if TYPE_CHECKING:
    from conftest import LocalSite


WEB = Path(__file__).parents[1] / "web"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from public_data import data_revision  # noqa: E402


ASTRO = WEB / "node_modules" / "astro" / "bin" / "astro.mjs"
BUN = shutil.which("bun")

pytestmark = pytest.mark.skipif(
    BUN is None or not ASTRO.exists(),
    reason="needs bun and web/node_modules (run `bun install` in web/)",
)


def test_calendar_downloads_import_across_dst_and_preserve_unknown_hours() -> None:
    """The real calendar writer round-trips through an independent ICS reader."""
    name = "Ö" * 80 + " \\,;\nBEGIN:VEVENT"
    cases = [
        (
            "2026-03-29",
            "01:30",
            "03:30",
            "2026-03-21T12:00:00Z",
            "2026-03-29T00:30:00+00:00",
            "2026-03-29T01:30:00+00:00",
        ),
        (
            "2026-10-25",
            "01:30",
            "03:30",
            "2026-10-20T12:00:00Z",
            "2026-10-24T23:30:00+00:00",
            "2026-10-25T02:30:00+00:00",
        ),
        (
            "2026-03-30",
            "17:00",
            None,
            "2026-03-21T12:00:00Z",
            "2026-03-30T15:00:00+00:00",
            "2026-03-30T15:00:00+00:00",
        ),
        (
            "2026-03-28",
            "20:00",
            "24:00",
            "2026-03-21T12:00:00Z",
            "2026-03-28T19:00:00+00:00",
            "2026-03-28T23:00:00+00:00",
        ),
        (
            "2026-03-29",
            None,
            None,
            "2026-03-21T12:00:00Z",
            "2026-03-29T00:00:00+00:00",
            "2026-03-30T00:00:00+00:00",
        ),
        (
            "2026-12-31",
            None,
            None,
            "2026-12-20T12:00:00Z",
            "2026-12-31T00:00:00+00:00",
            "2027-01-01T00:00:00+00:00",
        ),
        ("2026-03-29", "02:30", "04:00", "2026-03-21T12:00:00Z", None, None),
        ("2026-10-25", "02:30", "04:00", "2026-10-20T12:00:00Z", None, None),
        ("2026-03-29", "18:00", "17:00", "2026-03-21T12:00:00Z", None, None),
    ]
    payload = []
    for day, start, end, now, _, _ in cases:
        payload.append(
            {
                "now": now,
                "occasion": {
                    "id": "calendar:example",
                    "slug": "example",
                    "name": name,
                    "kind": "festival",
                    "startDate": day,
                    "endDate": day,
                    "location": "Square, Hannover; West",
                    "description": "One supported date.",
                    "sourceUrl": "https://example.com/event",
                    "status": "upcoming",
                    "programmeCount": 0,
                    "locationCount": 0,
                    "preview": [],
                    "programmePath": "occasions/example.json",
                    "scheduleConfidence": "continuous",
                    "occurrences": [
                        {
                            "date": day,
                            **({"startTime": start} if start else {}),
                            **({"endTime": end} if end else {}),
                        }
                    ],
                },
            }
        )
        occasion = payload[-1]["occasion"]
        occasion["deadlines"] = occasion_deadlines(occasion)
    result = subprocess.run(
        [
            BUN,
            "--eval",
            """
import { calendarAppointments, occasionCalendar } from './src/utils/occasionCalendar.ts';
const input = await Bun.stdin.json();
console.log(JSON.stringify(input.map(({ occasion, now }) => {
  const appointments = calendarAppointments(occasion, new Date(now));
  if (!appointments.length) return null;
  if (appointments.length !== 1) throw new Error('Expected one date');
  const stamp = now.replace('Z', '.123Z');
  return {
    content: occasionCalendar(occasion, appointments[0], stamp),
    changed: occasionCalendar({ ...occasion, name: 'Updated copy' }, appointments[0], stamp),
  };
})));
""",
        ],
        cwd=WEB,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for case, document in zip(cases, json.loads(result.stdout), strict=True):
        _, start, end, _, expected_begin, expected_end = case
        if expected_begin is None:
            assert document is None
            continue
        content = document["content"]
        assert content.count("\r\nBEGIN:VEVENT\r\n") == 1
        assert "\n" not in content.replace("\r\n", "")
        assert all(len(line.encode()) <= 75 for line in content.split("\r\n"))
        assert "RRULE" not in content
        calendar = Calendar(content)
        assert len(calendar.events) == 1
        event = next(iter(calendar.events))
        assert event.name == name + ("" if start else " (date reminder)")
        assert event.begin.isoformat() == expected_begin
        assert event.end.isoformat() == expected_end
        assert event.all_day == (start is None)
        assert event.location == "Square, Hannover; West"
        assert event.uid == next(iter(Calendar(document["changed"]).events)).uid
        if start and not end:
            assert "DTEND" not in content
        if not start:
            assert "Opening hours are not confirmed" in event.description


@pytest.mark.parametrize("rediscovered", [False, True], ids=["omitted", "rediscovered"])
def test_known_ended_occasions_reach_retained_pages_without_active_discovery(
    rediscovered: bool, local_site: LocalSite, tmp_path: Path
) -> None:
    now = datetime.now(BERLIN_TZ)
    root = tmp_path / "output"
    root.mkdir()
    definitions = [
        OccasionDefinition(
            id=f"retained:{offset}",
            slug=f"retained-{offset}",
            name=f"Retained festival {offset}",
            kind="festival",
            start_date=now.date() - timedelta(days=10),
            end_date=now.date() - timedelta(days=offset),
            location="Hannover",
            source_url=f"https://example.com/retained-{offset}",
            description="Source-supported festival details.",
            schedule_confidence="discrete" if offset == 7 else "continuous",
            occurrences=(Occurrence(now.date() - timedelta(days=offset)),),
            place=Place("Am Markte", "30159", "Hannover"),
        )
        for offset in (0, 1, 7, 8)
    ]
    prior_time = now - timedelta(days=9)
    programme = [
        Event(
            title=f"Programme for {definition.slug}",
            date=datetime.combine(
                definition.end_date, datetime.min.time(), tzinfo=BERLIN_TZ
            ),
            venue="Marktplatz",
            url=definition.source_url,
            category="radar",
            metadata={"occasion_id": definition.id},
        )
        for definition in definitions
    ]
    export_web_json(
        [],
        programme,
        root,
        45,
        now.year,
        generated_at=prior_time,
        occasion_definitions=definitions,
    )
    files = {
        f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
        for path in [
            root / "web_events.json",
            *sorted((root / "occasions").glob("*.json")),
        ]
    }
    serve_github_publication(local_site, files)
    current_definitions = definitions if rediscovered else []
    export_web_json(
        [],
        [],
        root,
        45,
        now.year,
        generated_at=now,
        occasion_definitions=current_definitions,
    )
    with httpx.Client(base_url=local_site.url) as client:
        carry_forward_occasions(
            root,
            definitions=current_definitions,
            now=now,
            client=client,
            repo="test/events",
        )
    manifest = json.loads((root / "web_events.json").read_text())
    assert {item["slug"] for item in manifest["occasions"]} == {
        "retained-0",
        "retained-1",
        "retained-7",
    }
    for offset in (1, 7):
        programme = json.loads((root / f"occasions/retained-{offset}.json").read_text())
        original = json.loads(files[f"web/output/occasions/retained-{offset}.json"])
        assert programme["meta"] == (
            {"updatedAt": now.strftime("%a %d %b %H:%M")}
            if rediscovered
            else original["meta"]
        )
        assert programme["occasion"] == {**original["occasion"], "status": "ended"}
        assert programme["programme"] == original["programme"]

    # A retained publication is itself valid input to the next production run.
    serve_github_publication(
        local_site,
        {
            f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
            for path in [
                root / "web_events.json",
                *sorted((root / "occasions").glob("*.json")),
            ]
        },
    )
    export_web_json([], [], root, 45, now.year, generated_at=now)
    with httpx.Client(base_url=local_site.url) as client:
        carry_forward_occasions(
            root, definitions=[], now=now, client=client, repo="test/events"
        )
    assert json.loads((root / "web_events.json").read_text()) == manifest

    # Even a stale publication must not rebuild a page beyond the seven dates.
    expired = json.loads(files["web/output/occasions/retained-8.json"])
    (root / "occasions/retained-8.json").write_text(json.dumps(expired))
    manifest["occasions"].append(expired["occasion"])
    (root / "web_events.json").write_text(json.dumps(manifest))
    dist = tmp_path / "dist"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("WEB_DATA_")
    }
    build = subprocess.run(
        [BUN, str(ASTRO), "build", "--root", str(WEB), "--outDir", str(dist)],
        cwd=tmp_path,
        env={
            **env,
            "SITE": "https://boringhannover.de",
            "WEB_DATA_ROOT": str(root),
            "WEB_DATA_MODE": "production",
        },
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    sitemap = (dist / "sitemap.xml").read_text()
    home = (dist / "index.html").read_text()
    index = (dist / "special/index.html").read_text()
    assert "/special/retained-0/" in sitemap
    active = BeautifulSoup(
        (dist / "special/retained-0/index.html").read_text(), "html.parser"
    )
    assert active.select_one('meta[name="robots"]') is None
    for offset in (1, 7, 8):
        url = f"/special/retained-{offset}/"
        assert url not in sitemap and url not in home and url not in index
    assert not (dist / "special/retained-8/index.html").exists()
    for offset in (1, 7):
        page = BeautifulSoup(
            (dist / f"special/retained-{offset}/index.html").read_text(), "html.parser"
        )
        assert page.select_one('meta[name="robots"]')["content"] == "noindex, follow"
        assert "Ended" in page.get_text()
        assert "Am Markte" in page.get_text()
        assert f"Programme for retained-{offset}" in page.get_text()
        assert page.select_one("[data-occasion-actions]") is None
        assert page.select_one('a[href="/special/"]') is not None
        assert page.select_one('[data-umami-event="occasion-source-open"]') is not None
        assert page.select_one(f'a[href="/special/retained-{8 - offset}/"]') is None


def test_christmas_facts_survive_carry_forward_and_reach_the_detail_sheet(
    local_site: LocalSite, tmp_path: Path
) -> None:
    now = datetime(2026, 11, 6, 12, tzinfo=BERLIN_TZ)
    events = fetch_all_events(
        sources={"christmas": serve_christmas_calendar(local_site)}, now=now
    )
    root = tmp_path / "output"
    root.mkdir()
    export_web_json(
        [],
        [],
        root,
        45,
        2026,
        generated_at=now,
        occasion_definitions=events["city_occasions"],
    )
    original = json.loads((root / "web_events.json").read_text())
    serve_github_publication(
        local_site,
        {
            f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
            for path in [
                root / "web_events.json",
                *sorted((root / "occasions").glob("*.json")),
            ]
        },
    )
    export_web_json([], [], root, 45, 2026, generated_at=now)
    with httpx.Client(base_url=local_site.url) as client:
        carry_forward_occasions(
            root, definitions=[], now=now, client=client, repo="test/events"
        )
    assert {
        item["slug"]: item
        for item in json.loads((root / "web_events.json").read_text())["occasions"]
    } == {item["slug"]: item for item in original["occasions"]}
    dist = tmp_path / "dist"
    # Render the captured season at the same Berlin instant as scrape and export.
    clock = tmp_path / "clock.mjs"
    clock.write_text(
        'import { setSystemTime } from "bun:test";\n'
        f"setSystemTime(new Date({json.dumps(now.isoformat())}));\n",
        encoding="utf-8",
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("WEB_DATA_", "PUBLIC_UMAMI_"))
    }
    build = subprocess.run(
        [
            BUN,
            "--preload",
            str(clock),
            str(ASTRO),
            "build",
            "--root",
            str(WEB),
            "--outDir",
            str(dist),
        ],
        cwd=tmp_path,
        env={
            **env,
            "WEB_DATA_ROOT": str(root),
            "WEB_DATA_MODE": "fixture",
            "PUBLIC_UMAMI_WEBSITE_ID": "00000000-0000-4000-8000-000000000077",
        },
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    zoo_html = (dist / "special/magische-lichterwelten-im-zoo/index.html").read_text()
    zoo = BeautifulSoup(zoo_html, "html.parser")
    text = zoo.get_text(" ", strip=True)
    assert "Adults:" in text and "from €23.80" in text
    assert "Children aged 5\u201317:" in text and "from €14.80" in text
    assert "Free entry" not in text
    # Sparse opening dates must not become a single continuous schema.org Event.
    assert '"@type":"Event"' not in zoo_html
    assert len(zoo.select("[data-occurrence-date]")) == 18
    assert zoo.select_one("details[data-schedule-more] > summary") is not None
    dates = {
        item["data-occurrence-date"] for item in zoo.select("[data-occurrence-date]")
    }
    assert "2026-11-23" not in dates and "2026-12-06" in dates
    index = (dist / "special/index.html").read_text()
    for record in original["occasions"]:
        assert f"/special/{record['slug']}/" in index

    # Numberless official streets/squares must reach both the visible facts
    # and Event JSON-LD after export and pinned-publication carry-forward.
    for slug, street, postal in [
        ("weihnachtsmarkt-hannover", "Am Markte", "30159"),
        ("weihnachtsmarkt-lister-meile", "Lister Meile", "30161"),
        ("adventsmarkt-in-doehren", "Fiedelerplatz", "30519"),
        ("weihnachtsdorf-am-hauptbahnhof", "Ernst-August-Platz", "30159"),
    ]:
        page = BeautifulSoup(
            (dist / "special" / slug / "index.html").read_text(), "html.parser"
        )
        assert f"{street} {postal} Hannover" in page.get_text(" ", strip=True)
        nodes = [
            json.loads(script.string)
            for script in page.select('script[type="application/ld+json"]')
        ]
        events = [node for node in nodes if node.get("@type") == "Event"]
        if slug == "weihnachtsdorf-am-hauptbahnhof":
            # Its excluded dates still prohibit a continuous-season Event.
            assert not events
        else:
            assert len(events) == 1
            assert events[0]["location"]["address"] == {
                "@type": "PostalAddress",
                "streetAddress": street,
                "postalCode": postal,
                "addressLocality": "Hannover",
                "addressCountry": "DE",
            }


def test_month_ahead_occasions_reach_export_carry_forward_and_built_site(
    local_site: LocalSite, tmp_path: Path
) -> None:
    now = datetime.now(BERLIN_TZ)

    def day(offset: int) -> date:
        return now.date() + timedelta(days=offset)

    listing_path = "/Veranstaltungskalender/Feste-Festivals"
    cards = []
    for offset in (15, 30, 31):
        slug = f"month-fest-{offset}"
        detail_path = f"{listing_path}/{slug}"
        cards.append(
            '<article class="interesting-single line-view-content">'
            f'<h2 class="interesting-single__title">{slug}</h2>'
            f'<span class="date__duration">{day(offset):%d.%m.%Y}</span>'
            '<a class="content__read-more" '
            f'href="https://www.hannover.de{detail_path}">mehr</a></article>'
        )
        local_site.pages[detail_path] = (
            200,
            '<div class="details"><div class="detail-row">'
            '<div class="detail-cell"><p>Termine</p></div>'
            '<div class="detail-cell">'
            f"<p>{day(offset):%d.%m.%Y} ab 14:00 bis 18:00 Uhr</p></div></div>"
            '<div class="detail-row"><div class="detail-cell"><p>Ort</p></div>'
            '<div class="detail-cell"><p>Parkbühne</p>'
            "<p>Ferdinand-Wilhelm-Fricke-Weg 8</p><p>30169 Hannover</p>"
            "</div></div></div>",
        )
    local_site.pages[listing_path] = (200, "".join(cards))

    class LocalCalendar(HannoverFestivalCalendarSource):
        CALENDAR_URL = f"{local_site.url}{listing_path}"

    events = fetch_all_events(sources={"calendar": LocalCalendar}, now=now)
    data_root = tmp_path / "output"
    data_root.mkdir()
    iso_year, iso_week, _ = now.isocalendar()
    export_web_json(
        [],
        [],
        data_root,
        iso_week,
        iso_year,
        occasion_definitions=events["city_occasions"],
        generated_at=now,
    )
    manifest = json.loads((data_root / "web_events.json").read_text())
    assert [item["slug"] for item in manifest["occasions"]] == [
        "month-fest-15",
        "month-fest-30",
    ]
    assert manifest["occasions"][1]["occurrences"] == [
        {"date": str(day(30)), "startTime": "14:00", "endTime": "18:00"}
    ]
    assert f"{listing_path}/month-fest-31" not in local_site.requests
    serve_github_publication(
        local_site,
        {
            f"web/output/{path.relative_to(data_root).as_posix()}": path.read_bytes()
            for path in [
                data_root / "web_events.json",
                *sorted((data_root / "occasions").glob("*.json")),
            ]
        },
    )
    # Both occasions are omitted on the next scrape, but still inside 30 days.
    export_web_json([], [], data_root, iso_week, iso_year, generated_at=now)
    with httpx.Client(base_url=local_site.url) as client:
        carry_forward_occasions(
            data_root, definitions=[], now=now, client=client, repo="test/events"
        )
    retained = json.loads((data_root / "web_events.json").read_text())
    assert retained["occasions"] == manifest["occasions"]

    dist = tmp_path / "dist"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("WEB_DATA_")
    }
    build = subprocess.run(
        [BUN, str(ASTRO), "build", "--root", str(WEB), "--outDir", str(dist)],
        cwd=tmp_path,
        env={**env, "WEB_DATA_ROOT": str(data_root), "WEB_DATA_MODE": "production"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    index = (dist / "special/index.html").read_text()
    for offset in (15, 30):
        assert f'href="/special/month-fest-{offset}/"' in index
        detail = (dist / f"special/month-fest-{offset}/index.html").read_text()
        assert "14:00\u201318:00" in detail
    assert "month-fest-31" not in index


def test_scraped_events_reach_the_built_site(
    local_site: LocalSite, tmp_path: Path
) -> None:
    now = datetime.now(BERLIN_TZ)
    tomorrow = now + timedelta(days=1)
    in_three_days = now + timedelta(days=3)

    local_site.pages["/astor"] = (
        200,
        json.dumps(
            {
                "genres": [],
                "movies": [{"id": 1, "name": "Pipeline Movie", "year": 2026}],
                "performances": [
                    {
                        "movieId": 1,
                        "begin": tomorrow.strftime("%Y-%m-%dT19:30:00"),
                        "language": "Sprache: Englisch",
                    }
                ],
            }
        ),
    )
    local_site.pages["/kulturpalast"] = (
        200,
        json.dumps(
            {
                "events": [
                    {
                        "title": "Pipeline Concert",
                        "url": "https://kulturpalast-hannover.de/event/pipeline/",
                        "start_date": f"{in_three_days:%Y-%m-%d} 20:00:00",
                        "all_day": False,
                        "tags": [{"name": "Live Music"}],
                    }
                ],
                "total_pages": 1,
            }
        ),
    )

    class LocalAstor(AstorSource):
        API_URL = f"{local_site.url}/astor"

    class LocalKulturpalast(KulturpalastLindenSource):
        API_URL = f"{local_site.url}/kulturpalast"
        # A source-owned occasion goes through the real discover_occasions().
        occasions = (
            OccasionDefinition(
                id="e2e:pipeline-fest",
                slug="pipeline-fest",
                name="Pipeline Fest",
                kind="festival",
                start_date=now.date(),
                end_date=in_three_days.date(),
                location="Kulturpalast Linden",
                source_url="https://www.hannover.de/Veranstaltungskalender/Pipeline-Fest",
                description="Ein Fest, das nur in diesem Test stattfindet.",
            ),
        )

    events = fetch_all_events(
        sources={"astor": LocalAstor, "kulturpalast": LocalKulturpalast}
    )
    data_root = tmp_path / "output"
    data_root.mkdir()
    iso_year, iso_week, _ = now.isocalendar()
    export_web_json(
        events["movies_this_week"],
        events["big_events_radar"],
        data_root,
        iso_week,
        iso_year,
        occasion_definitions=events["city_occasions"],
    )

    serve_github_publication(
        local_site,
        {
            f"web/output/{path.relative_to(data_root).as_posix()}": path.read_bytes()
            for path in [
                data_root / "web_events.json",
                *sorted((data_root / "occasions").glob("*.json")),
            ]
        },
    )
    prior = json.loads((data_root / "occasions/pipeline-fest.json").read_text())
    export_web_json(
        events["movies_this_week"],
        events["big_events_radar"],
        data_root,
        iso_week,
        iso_year,
        occasion_definitions=[],
        generated_at=now,
    )
    assert not (data_root / "occasions/pipeline-fest.json").exists()
    with httpx.Client(base_url=local_site.url) as client:
        carry_forward_occasions(
            data_root, definitions=[], now=now, client=client, repo="test/events"
        )
    retained = json.loads((data_root / "occasions/pipeline-fest.json").read_text())
    assert retained["meta"] == prior["meta"]

    dist = tmp_path / "dist"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("WEB_DATA_")
    }
    build = subprocess.run(
        [BUN, str(ASTRO), "build", "--root", str(WEB), "--outDir", str(dist)],
        cwd=tmp_path,
        env={**env, "WEB_DATA_ROOT": str(data_root), "WEB_DATA_MODE": "production"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr

    homepage = (dist / "index.html").read_text(encoding="utf-8")
    assert "Pipeline Movie" in homepage
    assert "Pipeline Concert" in homepage
    assert "Pipeline Fest" in homepage
    # Deploy and the freshness check compare the site with this value (#144).
    revision = data_revision(data_root)
    assert f'name="data-revision" content="{revision}"' in homepage
    occasion_page = dist / "special" / "pipeline-fest" / "index.html"
    html = occasion_page.read_text(encoding="utf-8")
    assert "Pipeline Fest" in html
    assert f"Checked {prior['meta']['updatedAt']}" in html


def test_cancelled_postponed_and_sold_out_rows_render_as_such(tmp_path: Path) -> None:
    """Adapter to built Radar: the four availability cases (#134)."""
    now = datetime.now(BERLIN_TZ)
    html = (Path(__file__).parent / "fixtures" / "zag_arena_listing.html").read_text(
        encoding="utf-8"
    )
    # The homepage Radar starts today, so move the captured dates into view.
    days = iter(range(1, 5))
    html = re.sub(
        r"\d{2}\.\d{2}\.\d{4}(\s+// \d{2}:\d{2})",
        lambda match: f"{now + timedelta(days=next(days)):%d.%m.%Y}{match.group(1)}",
        html,
    )
    zag = ZAGArenaSource()._parse_events(BeautifulSoup(html, "html.parser"), now, {})
    sold_out = Event(
        title="Sold Out Pipeline Show",
        date=now + timedelta(days=2),
        venue="LUX",
        url="https://www.lux-linden.de/konzerte/sold-out-pipeline-show/",
        category="radar",
        metadata={"status": "sold_out"},
    )
    data_root = tmp_path / "output"
    data_root.mkdir()
    iso_year, iso_week, _ = now.isocalendar()
    export_web_json([], [*zag, sold_out], data_root, iso_week, iso_year)

    dist = tmp_path / "dist"
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEB_DATA_")}
    build = subprocess.run(
        [BUN, str(ASTRO), "build", "--root", str(WEB), "--outDir", str(dist)],
        cwd=tmp_path,
        env={**env, "WEB_DATA_ROOT": str(data_root), "WEB_DATA_MODE": "production"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr

    soup = BeautifulSoup(
        (dist / "index.html").read_text(encoding="utf-8"), "html.parser"
    )
    rows = {
        row.select_one("h3").get_text(strip=True): row
        for row in soup.select("[data-event-item]")
    }
    labels = {
        title: [
            badge.get_text(strip=True) for badge in row.select("[data-event-status]")
        ]
        for title, row in rows.items()
    }
    assert labels == {
        "NIGHT OF THE PROMS": [],
        "KONSTANTINOS ARGIROS \u2013 ABGESAGT": ["Cancelled"],
        "PUR": [],
        "TESTKONZERT \u2013 VERSCHOBEN": ["Postponed"],
        "Sold Out Pipeline Show": ["Sold Out"],
    }
    cancelled = rows["KONSTANTINOS ARGIROS \u2013 ABGESAGT"].select_one("h3")
    assert "line-through" in (cancelled.get("class") or [])


def test_occasion_programme_shows_cancelled_and_postponed_rows(tmp_path: Path) -> None:
    """A LUX notice outside the title still reaches the occasion page (#165 review)."""
    now = datetime.now(BERLIN_TZ)
    show = now.replace(hour=20, minute=0, second=0, microsecond=0) + timedelta(days=2)
    occasion = OccasionDefinition(
        id="e2e:status-fest",
        slug="status-fest",
        name="Status Fest",
        kind="festival",
        start_date=now.date(),
        end_date=(now + timedelta(days=5)).date(),
        location="Hannover",
        source_url="https://www.hannover.de/Veranstaltungskalender/Status-Fest",
        description="Ein Fest, das nur in diesem Test stattfindet.",
        schedule_confidence="continuous",
    )
    captured = BeautifulSoup(
        (Path(__file__).parent / "fixtures" / "lux_programme.html").read_text(
            encoding="utf-8"
        ),
        "html.parser",
    )
    lux = {
        event.title: event
        for event in LuxSource()._parse_events(
            captured, datetime(2026, 7, 26, 12, 0, tzinfo=BERLIN_TZ)
        )
    }
    # The captured cards, moved onto the occasion's dates.
    programme = [
        replace(
            lux[title],
            date=show + timedelta(hours=offset),
            metadata={**lux[title].metadata, "occasion_id": occasion.id},
        )
        for title, offset in (
            ("TRAUMATIN", 0),  # "++ ABGESAGT ++", no start time
            ("MICHÈL VON WUSSOW", 24),  # "++ VERLEGT AUF 13.04.2027 ++"
            ("DRIVEN BY CLOCKWORK /W SUMMER GLOOM", 48),
        )
    ]
    data_root = tmp_path / "output"
    data_root.mkdir()
    iso_year, iso_week, _ = now.isocalendar()
    export_web_json(
        [], programme, data_root, iso_week, iso_year, occasion_definitions=[occasion]
    )
    published = json.loads((data_root / "occasions/status-fest.json").read_text())
    assert {row["title"]: row["status"] for row in published["programme"]} == {
        "TRAUMATIN": "cancelled",
        "MICHÈL VON WUSSOW": "postponed",
        "DRIVEN BY CLOCKWORK /W SUMMER GLOOM": "unknown",
    }

    dist = tmp_path / "dist"
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEB_DATA_")}
    build = subprocess.run(
        [BUN, str(ASTRO), "build", "--root", str(WEB), "--outDir", str(dist)],
        cwd=tmp_path,
        env={**env, "WEB_DATA_ROOT": str(data_root), "WEB_DATA_MODE": "production"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr

    page = BeautifulSoup(
        (dist / "special" / "status-fest" / "index.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    rows = {
        row.select_one("h4").get_text(strip=True): row
        for row in page.select("[data-programme-item]")
    }
    assert {
        title: [
            label.get_text(strip=True) for label in row.select("[data-event-status]")
        ]
        for title, row in rows.items()
    } == {
        "TRAUMATIN": ["Cancelled"],
        "MICHÈL VON WUSSOW": ["Postponed"],
        "DRIVEN BY CLOCKWORK /W SUMMER GLOOM": [],
    }
    assert "programme-item__title--cancelled" in rows["TRAUMATIN"].h4["class"]
    link = rows["TRAUMATIN"].select_one("a.programme-item__link")
    assert link["aria-label"] == "Open official details for TRAUMATIN (cancelled)"


def test_markup_in_scraped_text_stays_text_in_every_output(tmp_path: Path) -> None:
    """Entity-encoded markup is decoded on export, so each output must escape it.

    nginx runs SSI over the homepage and the sitemap, so an include directive
    must not survive either. Poster SVG and sitemap values have unit tests;
    a build only exposes the rasterised poster and validated slugs.
    """
    now = datetime.now(BERLIN_TZ)
    day = now.date() + timedelta(days=2)
    encoded = (
        "&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt;"
        "&lt;!--#include virtual='/x' --&gt; Fest; A, B"
    )
    text = (
        "</script><img src=x onerror=alert(1)><!--#include virtual='/x' --> Fest; A, B"
    )
    occasion = OccasionDefinition(
        id="e2e:markup",
        slug="markup",
        name=encoded,
        kind="festival",
        start_date=day,
        end_date=day,
        location=encoded,
        source_url="https://www.hannover.de/Veranstaltungskalender/Markup",
        description=encoded,
        schedule_confidence="continuous",
        occurrences=(Occurrence(day, start_time="14:00", end_time="18:00"),),
    )
    shows = [
        Event(
            title=encoded,
            date=datetime(day.year, day.month, day.day, 20, 0, tzinfo=BERLIN_TZ),
            venue=encoded[:100],
            url="https://example.com/show",
            category=category,
            metadata={"time": "20:00", "subtitle": encoded, **extra},
        )
        for category, extra in (
            ("movie", {"language": "Sprache: Englisch"}),
            ("radar", {}),
            ("radar", {"occasion_id": occasion.id}),
        )
    ]
    data_root = tmp_path / "output"
    data_root.mkdir()
    iso_year, iso_week, _ = now.isocalendar()
    export_web_json(
        shows[:1],
        shows[1:],
        data_root,
        iso_week,
        iso_year,
        occasion_definitions=[occasion],
    )

    dist = tmp_path / "dist"
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEB_DATA_")}
    build = subprocess.run(
        [BUN, str(ASTRO), "build", "--root", str(WEB), "--outDir", str(dist)],
        cwd=tmp_path,
        env={**env, "WEB_DATA_ROOT": str(data_root), "WEB_DATA_MODE": "production"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr

    pages = [dist / "index.html", dist / "special/index.html"]
    detail = dist / "special/markup/index.html"
    for page in [*pages, detail]:
        html = page.read_text(encoding="utf-8")
        assert "<!--#include" not in html, page
        soup = BeautifulSoup(html, "html.parser")
        assert not soup.select("[onerror]"), page
        assert "onerror=alert(1)" in soup.get_text(), page
    assert "<!--#include" not in (dist / "sitemap.xml").read_text(encoding="utf-8")

    soup = BeautifulSoup(detail.read_text(encoding="utf-8"), "html.parser")
    json_ld = [
        json.loads(script.string)
        for script in soup.select('script[type="application/ld+json"]')
    ]
    (event,) = [item for item in json_ld if item.get("@type") == "Event"]
    assert (event["name"], event["location"]["name"]) == (
        text,
        to_plain_text(encoded, MAX_VENUE_LENGTH),
    )

    calendar = dist / f"special/markup/calendar/{day}.ics"
    (appointment,) = Calendar(calendar.read_text(encoding="utf-8")).events
    assert appointment.name == text
