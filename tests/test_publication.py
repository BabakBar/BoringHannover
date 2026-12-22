"""A production run that cannot publish or back up must not report success.

The site serves whatever was last committed, so a run that scrapes but fails
to sync leaves stale data up. Reporting success there hides the outage from
the scheduler, which is how the 28 Aug data stayed live for two run cycles.
A run whose sources make its output unsafe must not replace the site at all.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from bs4 import BeautifulSoup

from boringhannover import github_sync, main, source_outcomes
from boringhannover.aggregator import fetch_all_events
from boringhannover.constants import BERLIN_TZ
from boringhannover.event_time import CONFIRMED_TIME, FALLBACK_TIME
from boringhannover.github_sync import (
    WEB_EVENTS_REPO_PATH,
    WEB_OCCASIONS_REPO_DIR,
    _normalize_events_json,
)
from boringhannover.models import Event
from boringhannover.occasions import OccasionDefinition, Occurrence
from boringhannover.output import export_run
from boringhannover.publication import (
    _MAX_FILE_BYTES,
    _MAX_PUBLICATION_BYTES,
    reconcile_occasions,
)
from boringhannover.source_outcomes import SourceOutcome
from boringhannover.sources.base import BaseSource
from boringhannover.sources.festivals.hannover_calendar import (
    HannoverFestivalCalendarSource,
)
from conftest import serve_github_publication


if TYPE_CHECKING:
    from collections.abc import Callable

    from conftest import LocalGitHub, LocalSite


FIXTURES = Path(__file__).parent / "fixtures"
LISTING_PATH = "/Veranstaltungskalender/Feste-Festivals"
LOAD_MORE_PATH = "/api/v1/view/533295/10/10/line"
FETCHED = SourceOutcome("venue", "fetch", "success", 1, "unknown")
DISCOVERED = SourceOutcome("festivals", "discover_occasions", "empty", 0, "complete")
DISCOVERED_ONE = SourceOutcome(
    "festivals", "discover_occasions", "success", 1, "complete"
)
PARTIAL = SourceOutcome(
    "festivals", "discover_occasions", "partial", 2, "incomplete", "page 2 failed"
)
CONCERT = Event(
    title="Concert",
    date=datetime(2026, 10, 16, 20, 0, tzinfo=BERLIN_TZ),
    venue="Venue",
    url="https://example.com/concert",
    category="radar",
)
SAFE = {
    "movies_this_week": [],
    "big_events_radar": [CONCERT],
    "source_outcomes": [FETCHED, DISCOVERED],
}
UNSAFE = {**SAFE, "source_outcomes": [FETCHED, PARTIAL]}


@pytest.fixture(autouse=True)
def _local_calendar_is_the_critical_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """These runs use one local calendar, "festivals", in place of the
    production discovery adapters, so it is the discovery a run must observe."""
    monkeypatch.setattr(source_outcomes, "CRITICAL_DISCOVERY", frozenset({"festivals"}))


@pytest.mark.parametrize(
    (
        "events_data",
        "local",
        "sync_configured",
        "sync_ok",
        "backup_ok",
        "succeeded",
        "calls",
    ),
    [
        pytest.param(SAFE, False, True, True, True, True, ["sync", "backup"], id="ok"),
        pytest.param(
            SAFE,
            False,
            True,
            False,
            True,
            False,
            ["sync", "backup"],
            id="sync-fails",
        ),
        pytest.param(
            SAFE,
            False,
            False,
            True,
            True,
            False,
            [],
            id="sync-not-configured",
        ),
        # Fresh data still goes out; the gap in the history fails the run.
        pytest.param(
            SAFE,
            False,
            True,
            True,
            False,
            False,
            ["sync", "backup"],
            id="backup-fails",
        ),
        pytest.param(SAFE, True, False, False, False, True, [], id="local-skips-both"),
        # Unsafe output is neither backed up nor published.
        pytest.param(UNSAFE, False, True, True, True, False, [], id="unsafe"),
        # Sources answered, but nothing would be published.
        pytest.param(
            {**SAFE, "big_events_radar": []},
            False,
            True,
            True,
            True,
            False,
            [],
            id="empty-replacement",
        ),
        # A local run publishes nothing, so it only warns.
        pytest.param(UNSAFE, True, True, True, True, True, [], id="local-unsafe"),
    ],
)
def test_run_reports_publication_and_backup_failures(
    monkeypatch: pytest.MonkeyPatch,
    events_data: dict[str, object],
    local: bool,
    sync_configured: bool,
    sync_ok: bool,
    backup_ok: bool,
    succeeded: bool,
    calls: list[str],
) -> None:
    recorded: list[str] = []

    def backup(output_dir: str) -> bool:
        recorded.append("backup")
        assert output_dir == "output"
        return backup_ok

    def sync(output_dir: str, **_: object) -> tuple[bool, list[str]]:
        recorded.append("sync")
        assert output_dir == "output"
        return sync_ok, []

    monkeypatch.setattr(
        main,
        "fetch_all_events",
        lambda **_: events_data,
    )
    monkeypatch.setattr(main, "export_run", lambda _events, **_: None)
    monkeypatch.setattr(main, "backup_run", backup)
    monkeypatch.setattr(main, "should_sync", lambda: sync_configured)
    monkeypatch.setattr(main, "publish_web_data", sync)

    assert main.run(local=local) is succeeded
    assert recorded == calls


def _serve_empty_listing(site: LocalSite) -> None:
    site.pages[LISTING_PATH] = (200, _region_only_listing())


def _serve_failed_listing(site: LocalSite) -> None:
    site.pages[LISTING_PATH] = (500, "")


def _serve_listing_with_failed_page(site: LocalSite) -> None:
    listing = (FIXTURES / "hannover_festivals_listing.html").read_text("utf-8")
    site.pages[LISTING_PATH] = (200, listing)
    site.pages[LOAD_MORE_PATH] = (502, "")


def _region_only_listing() -> str:
    """The captured listing with only its Langenhagen card: read, then filtered."""
    soup = BeautifulSoup(
        (FIXTURES / "hannover_festivals.html").read_text("utf-8"), "html.parser"
    )
    for card in soup.select("article"):
        if "Langenhagen" not in card.get_text():
            card.decompose()
    return str(soup)


@pytest.mark.parametrize(
    ("serve", "venue", "published", "occasions", "reason"),
    [
        pytest.param(
            _serve_empty_listing, "ok", True, [], None, id="empty-discovery-publishes"
        ),
        pytest.param(
            _serve_failed_listing,
            "ok",
            False,
            [],
            "Not publishing: incomplete occasion discovery: festivals "
            "discover_occasions: failed, 0 usable, completion incomplete "
            "(HTTPStatusError: Server error '500 Internal Server Error'",
            id="failed-discovery-refused",
        ),
        # The rows read are exported for diagnosis, but some rows are not
        # proof that publishing is safe.
        pytest.param(
            _serve_listing_with_failed_page,
            "ok",
            False,
            [
                "hannover-festivals:oktoberfest-2026",
                "hannover-festivals:hannover-wies-27n",
            ],
            "Not publishing: incomplete occasion discovery: festivals "
            "discover_occasions: partial",
            id="partial-discovery-refused",
        ),
        pytest.param(
            _serve_empty_listing,
            "fails",
            False,
            [],
            "Not publishing: no events to publish: venue fetch: failed",
            id="total-fetch-failure-refused",
        ),
        # Rows a source returned are not publishable if all have ended.
        pytest.param(
            _serve_empty_listing,
            "stale",
            False,
            [],
            "Not publishing: no events to publish",
            id="only-expired-rows-refused",
        ),
    ],
)
def test_run_publishes_only_safe_source_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    local_site: LocalSite,
    tmp_path: Path,
    serve: Callable[[LocalSite], None],
    venue: str,
    published: bool,
    occasions: list[str],
    reason: str | None,
) -> None:
    """Real aggregation of localhost sources decides whether main.run publishes."""
    serve(local_site)
    when = datetime.now(BERLIN_TZ) + timedelta(days=-30 if venue == "stale" else 1)

    class Venue(BaseSource):
        source_name = "Venue"
        source_type = "concert"

        def fetch(self, *, now: datetime) -> list[Event]:
            if venue == "fails":
                msg = "venue unreachable"
                raise ConnectionError(msg)
            return [
                Event(
                    title="Concert",
                    date=when,
                    venue="Venue",
                    url="https://example.com/concert",
                    category="radar",
                )
            ]

    # Detail pages are requested from this origin too; unserved ones are 404.
    class Festivals(HannoverFestivalCalendarSource):
        CALENDAR_URL = f"{local_site.url}{LISTING_PATH}"

    recorded: list[str] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        main,
        "fetch_all_events",
        lambda **kwargs: fetch_all_events(
            sources={"venue": Venue, "festivals": Festivals}, **kwargs
        ),
    )
    monkeypatch.setattr(main, "backup_run", lambda _: recorded.append("backup") or True)
    monkeypatch.setattr(main, "should_sync", lambda: True)
    monkeypatch.setattr(
        main,
        "publish_web_data",
        lambda *_args, **_kwargs: (recorded.append("sync"), (True, []))[1],
    )

    assert main.run() is published
    assert recorded == (["sync", "backup"] if published else [])
    if reason is not None:
        assert reason in caplog.text
    # Every run writes its local output; the archive keeps each occasion read.
    assert (tmp_path / "output" / "web_events.json").exists()
    (archive,) = (tmp_path / "output" / "archive").glob("*.json")
    discovered = [
        occasion["id"]
        for occasion in json.loads(archive.read_text("utf-8"))["occasions"]
        if occasion["id"].startswith("hannover-festivals:")
    ]
    assert discovered == occasions


def test_sync_change_detection_ignores_only_the_timestamps() -> None:
    """Avoid committing and redeploying timestamp-only changes."""

    def normalized(meta: dict, **content: object) -> bytes:
        return _normalize_events_json(json.dumps({"meta": meta, **content}).encode())

    base = {"week": 31, "year": 2026}
    earlier = {
        **base,
        "updatedAt": "Sun 26 Jul 16:08",
        "updatedAtISO": "2026-07-26T16:08:00+02:00",
    }
    later = {
        **base,
        "updatedAt": "Fri 14 Aug 09:01",
        "updatedAtISO": "2026-08-14T09:01:49+02:00",
    }

    assert normalized(earlier, movies=[]) == normalized(later, movies=[])
    assert normalized(earlier, movies=[]) != normalized(earlier, movies=["new"])


@pytest.mark.parametrize(
    "programme_source", ["absent", "explicit-id", "title", "sticky-cancellation"]
)
def test_run_carries_known_publication_through_complete_discovery_omission(
    programme_source: str,
    monkeypatch: pytest.MonkeyPatch,
    local_github: LocalGitHub,
    tmp_path: Path,
) -> None:
    """Real exports and real Git commits go through main.run twice."""
    now = datetime.now(BERLIN_TZ)
    tomorrow = now + timedelta(days=1)
    occasion = OccasionDefinition(
        id="test:known",
        slug="known",
        name="Known festival",
        kind="festival",
        start_date=now.date(),
        end_date=(now + timedelta(days=5)).date(),
        location="Hannover",
        source_url="https://example.com/known",
        description="A known festival.",
        schedule_confidence="continuous",
    )
    event = Event(
        title="Fresh concert",
        date=tomorrow,
        venue="Venue",
        url="https://example.com/fresh",
        category="radar",
    )
    programme = Event(
        title="Known festival first show",
        date=tomorrow,
        venue="Venue",
        url="https://example.com/programme",
        category="radar",
        metadata={} if programme_source == "title" else {"occasion_id": occasion.id},
    )
    definitions = [occasion]
    if programme_source == "sticky-cancellation":
        programme.metadata["status"] = "cancelled"
    events = [event, programme]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        main,
        "fetch_all_events",
        lambda **_: {
            "movies_this_week": [],
            "big_events_radar": events,
            "city_occasions": definitions,
            "source_outcomes": [
                FETCHED,
                SourceOutcome(
                    "festivals",
                    "discover_occasions",
                    "success" if definitions else "empty",
                    len(definitions),
                    "complete",
                ),
            ],
        },
    )
    monkeypatch.setattr(main, "should_sync", lambda: True)
    backed_up = []
    monkeypatch.setattr(main, "backup_run", lambda _: backed_up.append(True) or True)
    assert main.run()
    prior_programme = json.loads(
        local_github.files()["web/output/occasions/known.json"]
    )
    orphaned = local_github.commit(
        {"web/output/occasions/orphan.json": b"{not inventory"}, "another writer"
    )
    definitions.clear()
    if programme_source == "absent":
        events.remove(programme)
    else:
        events.append(
            replace(
                programme,
                title="Known festival new show",
                url="https://example.com/new-programme",
            )
        )
        if programme_source == "sticky-cancellation":
            events[1] = replace(programme, metadata={"occasion_id": occasion.id})
    event = Event(
        title="Newly discovered concert",
        date=tomorrow,
        venue="Venue",
        url="https://example.com/new",
        category="radar",
    )
    events[0] = event
    assert main.run()

    manifest = json.loads((tmp_path / "output/web_events.json").read_text())
    assert [item["id"] for item in manifest["occasions"]] == [occasion.id]
    retained = json.loads((tmp_path / "output/occasions/known.json").read_text())
    assert [item["title"] for item in manifest["concerts"]] == [event.title]
    assert retained["meta"] == prior_programme["meta"]
    if programme_source == "absent":
        assert retained == prior_programme
    else:
        assert {item["title"] for item in retained["programme"]} == {
            programme.title,
            "Known festival new show",
        }
        assert len(retained["programme"]) == 2
        assert retained["occasion"]["programmeCount"] == 2
        if programme_source == "sticky-cancellation":
            assert (
                next(
                    item
                    for item in retained["programme"]
                    if item["title"] == programme.title
                )["status"]
                == "cancelled"
            )
    assert manifest["occasions"][0] == retained["occasion"]
    assert manifest["concerts"][0]["title"] == event.title
    assert backed_up == [True, True]
    # One commit on the head it reconciled, removing the unreferenced file.
    (commit, parents, _), *_ = local_github.history()
    assert parents == [orphaned]
    published = local_github.files()
    assert "web/output/occasions/orphan.json" not in published
    assert json.loads(published["web/output/web_events.json"]) == manifest
    assert json.loads(published["web/output/occasions/known.json"]) == retained
    assert "web/output/occasions/orphan.json" in local_github.changed_paths(commit)


def _snapshot(root: Path) -> dict[str, bytes]:
    """An exported output directory as the repository paths it publishes."""
    return {
        f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
        for path in [root / "web_events.json", *sorted(root.glob("occasions/*.json"))]
    }


@pytest.fixture
def known_publication(
    tmp_path: Path,
) -> tuple[OccasionDefinition, Event, dict[str, bytes]]:
    now = datetime.now(BERLIN_TZ)
    occasion = OccasionDefinition(
        id="test:known",
        slug="known",
        name="Known festival",
        kind="festival",
        start_date=(now - timedelta(days=2)).date(),
        end_date=(now + timedelta(days=5)).date(),
        location="Hannover",
        source_url="https://example.com/known",
        description="A known festival.",
        schedule_confidence="continuous",
        source_status="scheduled",
    )
    event = Event(
        title="Fresh concert",
        date=now + timedelta(days=1),
        venue="Venue",
        url="https://example.com/fresh",
        category="radar",
    )
    root = tmp_path / "prior"
    export_run(
        {
            "movies_this_week": [],
            "big_events_radar": [event],
            "city_occasions": [occasion],
            "source_outcomes": [FETCHED],
        },
        root,
        now=now - timedelta(days=1),
    )
    return (
        occasion,
        event,
        {
            f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
            for path in [root / "web_events.json", root / "occasions/known.json"]
        },
    )


REF = ("PATCH", "/repos/test/events/git/refs/heads/master")


@pytest.mark.parametrize(
    ("case", "succeeds", "new_commits", "reads"),
    [
        pytest.param("changed", True, 1, 1, id="one-commit-per-run"),
        pytest.param(
            "timestamp-only", True, 0, 2, id="timestamp-only-run-commits-nothing"
        ),
        # Writer B commits a new occasion after A pinned the head: A's ref
        # update is refused, so A reconciles again on B and keeps B's programme.
        pytest.param("another-writer", True, 2, 2, id="second-writer-is-reconciled"),
        pytest.param("no-op-race", True, 2, 3, id="no-op-rechecks-the-head"),
        # The ref moved but its response was lost: asking the branch settles
        # it without another reconciliation.
        pytest.param("lost-response", True, 1, 1, id="lost-ref-response-is-idempotent"),
        pytest.param("ref-refused", False, 0, 1, id="refused-ref-update-keeps-head"),
        pytest.param("commit-fails", False, 0, 1, id="failure-before-ref-keeps-head"),
        pytest.param("always-moving", False, 3, 3, id="bounded-retries"),
    ],
)
def test_run_publishes_one_validated_commit_on_the_reconciled_head(
    case: str,
    succeeds: bool,
    new_commits: int,
    reads: int,
    known_publication: tuple[OccasionDefinition, Event, dict[str, bytes]],
    monkeypatch: pytest.MonkeyPatch,
    local_github: LocalGitHub,
    tmp_path: Path,
) -> None:
    """Per-file commits exposed torn snapshots to the deploy (#143). Each run
    now lands as one commit whose parent is the head it reconciled against,
    and the unreferenced programmes leave in that same commit."""
    definition, event, files = known_publication
    expired = f"{WEB_OCCASIONS_REPO_DIR}/expired.json"
    seed = local_github.commit({**files, expired: b"{}"}, "prior publication")
    other = replace(
        definition,
        id="test:other",
        slug="other",
        name="Other festival",
        source_url="https://example.com/other",
    )
    run_data = {
        "movies_this_week": [],
        "big_events_radar": [replace(event, title="Fresh concert, new details")],
        "city_occasions": [definition],
        "source_outcomes": [FETCHED, DISCOVERED_ONE],
    }
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "fetch_all_events", lambda **_: run_data)
    monkeypatch.setattr(main, "should_sync", lambda: True)
    backups: list[str] = []
    monkeypatch.setattr(main, "backup_run", lambda _: backups.append("ok") or True)

    def another_writer() -> None:
        snapshot = tmp_path / "writer-b"
        export_run(
            {
                **run_data,
                "big_events_radar": [replace(event, title="Writer B concert")],
                "city_occasions": [definition, other],
            },
            snapshot,
        )
        local_github.commit(
            _snapshot(snapshot),
            "writer B",
        )

    def keep_moving() -> None:
        local_github.commit({"README.md": f"{len(local_github.history())}".encode()})
        local_github.before[REF] = keep_moving

    if case in {"timestamp-only", "no-op-race"}:
        assert main.run()
        seed = local_github.head()
        if case == "no-op-race":
            # The pinned commit is A's snapshot. B replaces it before A can
            # decide whether its timestamp-only candidate is already published.
            tree = local_github.git("show", "-s", "--format=%T", seed).strip()
            local_github.before[("GET", f"/repos/test/events/git/trees/{tree}")] = (
                another_writer
            )
    elif case == "another-writer":
        local_github.before[REF] = another_writer
    elif case == "lost-response":
        local_github.lose[REF] = 502
    elif case == "ref-refused":
        local_github.before[REF] = lambda: 403
    elif case == "commit-fails":
        local_github.before[("POST", "/repos/test/events/git/commits")] = lambda: 500
    elif case == "always-moving":
        local_github.before[REF] = keep_moving

    assert main.run() is succeeds

    history = local_github.history()
    assert [commit for commit, _, _ in history].index(seed) == new_commits
    assert local_github.requests.count(("GET", "/repos/test/events")) == reads
    assert backups == (
        ["ok", "ok"] if case in {"timestamp-only", "no-op-race"} else ["ok"]
    )
    if not succeeds:
        if case != "always-moving":
            assert history[0][0] == seed
        assert all(
            subject != github_sync.COMMIT_MESSAGE
            for _, _, subject in history[:new_commits]
        )
        return
    if case == "timestamp-only":
        return
    (commit, parents, subject), *_ = history
    assert subject == github_sync.COMMIT_MESSAGE
    assert parents == [history[1][0]]
    output = tmp_path / "output"
    published = {
        path: raw
        for path, raw in local_github.files().items()
        if path.startswith("web/output/")
    }
    snapshot = _snapshot(output)
    # Exactly the reconciled snapshot: manifest plus the programmes it references.
    # Files this commit left alone differ from it at most in their timestamps.
    assert published.keys() == snapshot.keys()
    changed = local_github.changed_paths(commit)
    for path, raw in snapshot.items():
        if path in changed:
            assert published[path] == raw
        assert _normalize_events_json(published[path]) == _normalize_events_json(raw)
    assert local_github.files()["README.md"] == b"# events\n"
    slugs = [
        row["slug"] for row in json.loads(published[WEB_EVENTS_REPO_PATH])["occasions"]
    ]
    assert changed == (
        [WEB_EVENTS_REPO_PATH]
        if case == "no-op-race"
        else [expired, WEB_EVENTS_REPO_PATH]
    )
    if case in {"another-writer", "no-op-race"}:
        assert history[1][2] == "writer B"
        assert slugs == ["known", "other"]
    else:
        assert slugs == ["known"]


def test_carried_programmes_use_the_export_year_at_an_iso_year_boundary(
    local_site: LocalSite,
    tmp_path: Path,
) -> None:
    from boringhannover.github_sync import carry_forward_occasions

    now = datetime(2027, 1, 1, 12, tzinfo=BERLIN_TZ)
    definition = OccasionDefinition(
        id="test:year",
        slug="year",
        name="Year festival",
        kind="festival",
        start_date=(now - timedelta(days=1)).date(),
        end_date=(now + timedelta(days=2)).date(),
        location="Hannover",
        source_url="https://example.com/year",
        description="Year fixture.",
        schedule_confidence="continuous",
    )
    event = Event(
        title="Year festival show",
        date=now + timedelta(days=1),
        venue="Venue",
        url="https://example.com/show",
        category="radar",
        metadata={"occasion_id": definition.id},
    )
    data = {
        "movies_this_week": [],
        "big_events_radar": [event],
        "city_occasions": [definition],
        "source_outcomes": [FETCHED],
    }
    root = tmp_path / "output"
    export_run(data, root, now=now - timedelta(days=1))
    serve_github_publication(
        local_site,
        {
            f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
            for path in [root / "web_events.json", root / "occasions/year.json"]
        },
    )
    export_run({**data, "city_occasions": []}, root, now=now)
    with httpx.Client(base_url=local_site.url) as client:
        carry_forward_occasions(
            root,
            definitions=[],
            events=[event],
            now=now,
            client=client,
            repo="test/events",
        )
    manifest = json.loads((root / "web_events.json").read_text())
    assert manifest["concerts"] == []
    programme = json.loads((root / "occasions/year.json").read_text())
    assert len(programme["programme"]) == 1
    assert programme["programme"][0]["dateISO"] == "2027-01-02"


def test_run_commits_over_a_legacy_upload_that_outlived_its_manifest(
    known_publication: tuple[OccasionDefinition, Event, dict[str, bytes]],
    monkeypatch: pytest.MonkeyPatch,
    local_github: LocalGitHub,
    tmp_path: Path,
) -> None:
    """The per-file writer could stop between a programme and its manifest.
    The first one-commit run reconciles the last coherent snapshot and
    replaces the torn head with a coherent one on top of it."""
    prior, event, files = known_publication
    coherent = local_github.commit(files, "legacy coherent publication")
    torn = json.loads(files["web/output/occasions/known.json"])
    torn["occasion"]["description"] = "Uploaded before its manifest."
    local_github.commit(
        {"web/output/occasions/known.json": json.dumps(torn).encode()},
        "legacy programme upload",
    )
    torn_head = local_github.head()
    definition = replace(prior, description="Fresh source facts.")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        main,
        "fetch_all_events",
        lambda **_: {
            "movies_this_week": [],
            "big_events_radar": [event],
            "city_occasions": [definition],
            "source_outcomes": [FETCHED, DISCOVERED_ONE],
        },
    )
    monkeypatch.setattr(main, "should_sync", lambda: True)
    monkeypatch.setattr(main, "backup_run", lambda _: True)

    assert main.run() is True

    (_, parents, _), *_ = local_github.history()
    assert parents == [torn_head]
    assert ("GET", f"/repos/test/events/commits/{coherent}") in local_github.requests
    published = local_github.files()
    manifest = json.loads(published[WEB_EVENTS_REPO_PATH])
    programme = json.loads(published["web/output/occasions/known.json"])
    assert manifest["occasions"][0]["description"] == definition.description
    assert programme["occasion"] == manifest["occasions"][0]


def test_run_publishes_everything_else_when_one_occasion_changes_identity(
    known_publication: tuple[OccasionDefinition, Event, dict[str, bytes]],
    monkeypatch: pytest.MonkeyPatch,
    local_github: LocalGitHub,
    tmp_path: Path,
) -> None:
    prior, event, files = known_publication
    local_github.commit(files, "prior publication")
    fresh_event = replace(event, title="Fresh concert after the incident")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        main,
        "fetch_all_events",
        lambda **_: {
            "movies_this_week": [],
            "big_events_radar": [fresh_event],
            "city_occasions": [replace(prior, slug="renamed")],
            "source_outcomes": [FETCHED, DISCOVERED_ONE],
        },
    )
    monkeypatch.setattr(main, "should_sync", lambda: True)
    monkeypatch.setattr(main, "backup_run", lambda _: True)

    assert main.run() is False

    published = json.loads(local_github.files()[WEB_EVENTS_REPO_PATH])
    assert local_github.history()[0][2] == github_sync.COMMIT_MESSAGE
    assert [row["slug"] for row in published["occasions"]] == ["known"]
    assert [row["title"] for row in published["concerts"]] == [fresh_event.title]


@pytest.mark.parametrize(
    "history",
    ["coherent-head", "nearest-coherent", "changed-manifest", "unavailable-parent"],
)
def test_recovery_preserves_programme_only_updates_without_rewinding_new_manifests(
    history: str,
    known_publication: tuple[OccasionDefinition, Event, dict[str, bytes]],
    local_site: LocalSite,
    tmp_path: Path,
) -> None:
    from boringhannover.publication import read_publication

    definition, event, _ = known_publication
    root = tmp_path / "versions"
    export_run(
        {
            "movies_this_week": [],
            "big_events_radar": [
                replace(
                    event,
                    title=f"Known festival show {index}",
                    date=event.date + timedelta(minutes=index),
                    metadata={"occasion_id": definition.id},
                )
                for index in range(4)
            ],
            "city_occasions": [definition],
            "source_outcomes": [FETCHED],
        },
        root,
    )
    manifest = (root / "web_events.json").read_bytes()
    programme = json.loads((root / "occasions/known.json").read_bytes())
    files = {
        "web/output/web_events.json": manifest,
        "web/output/occasions/known.json": json.dumps(programme).encode(),
    }
    programme["programme"][-1]["status"] = "cancelled"
    updated = {
        **files,
        "web/output/occasions/known.json": json.dumps(programme).encode(),
    }
    mixed = json.loads(updated["web/output/occasions/known.json"])
    mixed["occasion"]["description"] = "Upload not yet referenced by the manifest."
    head = {**updated, "web/output/occasions/known.json": json.dumps(mixed).encode()}
    if history == "coherent-head":
        head = updated
    if history == "changed-manifest":
        old_manifest = json.loads(manifest)
        old_manifest["occasions"][0]["name"] = "An older publication"
        updated["web/output/web_events.json"] = json.dumps(old_manifest).encode()
    for revision, tree_sha, snapshot, parents in [
        ("e" * 40, "f" * 40, files, ()),
        ("c" * 40, "d" * 40, updated, ("e" * 40,)),
        ("a" * 40, "b" * 40, head, ("c" * 40,)),
    ]:
        serve_github_publication(
            local_site, snapshot, revision=revision, tree_sha=tree_sha, parents=parents
        )
        for path, value in list(local_site.pages.items()):
            if "/contents/" in path and "?" not in path:
                local_site.pages[f"{path}?ref={revision}"] = value
    if history == "unavailable-parent":
        local_site.pages[f"/repos/test/events/commits/{'c' * 40}"] = (503, "{}")
    with httpx.Client(base_url=local_site.url) as client:
        if history == "changed-manifest":
            with pytest.raises(ValueError, match="rewinding a changed"):
                read_publication(client, "test/events")
        elif history == "unavailable-parent":
            with pytest.raises(httpx.HTTPStatusError):
                read_publication(client, "test/events")
        else:
            restored = read_publication(client, "test/events")
            # Occasions come from the coherent commit; writes go on the head.
            assert restored.revision == "a" * 40
            assert restored.tree == "b" * 40
            occasions = restored.occasions
            assert occasions[definition.id]["programme"][-1]["status"] == "cancelled"
            assert f"/repos/test/events/commits/{'e' * 40}" not in local_site.requests
            if history == "coherent-head":
                assert (
                    f"/repos/test/events/commits/{'c' * 40}" not in local_site.requests
                )


@pytest.mark.parametrize(
    "fault",
    [
        "inaccessible-repo",
        "manifest-404",
        "manifest-503",
        "malformed-json",
        "invalid-number",
        "duplicate-key",
        "missing-programme",
        "mixed-summaries",
        "duplicate-identity",
        "unsafe-path",
        "invalid-schedule",
        "invalid-minimum-price",
        "minimum-free-entry",
        "symlink",
        "truncated-tree",
        "wrong-blob",
        "oversized-file",
        "partial-discovery",
        "local-run",
    ],
)
def test_run_never_backs_up_or_publishes_unvalidated_prior_state(
    fault: str,
    known_publication: tuple[OccasionDefinition, Event, dict[str, bytes]],
    monkeypatch: pytest.MonkeyPatch,
    local_site: LocalSite,
    tmp_path: Path,
) -> None:
    from boringhannover import github_sync

    _, event, files = known_publication
    manifest_path = "web/output/web_events.json"
    programme_path = "web/output/occasions/known.json"
    manifest = json.loads(files[manifest_path])
    if fault == "malformed-json":
        files[manifest_path] = b"{broken"
    elif fault == "invalid-number":
        files[manifest_path] = files[manifest_path][:-1] + b', "bad": NaN}'
    elif fault == "duplicate-key":
        files[manifest_path] = files[manifest_path][:-1] + b', "occasions": []}'
    elif fault == "missing-programme":
        del files[programme_path]
    elif fault == "mixed-summaries":
        programme = json.loads(files[programme_path])
        programme["occasion"]["name"] = "New facts uploaded before the manifest"
        files[programme_path] = json.dumps(programme).encode()
    elif fault == "duplicate-identity":
        manifest["occasions"].append(manifest["occasions"][0])
        files[manifest_path] = json.dumps(manifest).encode()
    elif fault == "unsafe-path":
        manifest["occasions"][0]["programmePath"] = "occasions/../../outside.json"
        files[manifest_path] = json.dumps(manifest).encode()
    elif fault == "invalid-schedule":
        manifest["occasions"][0]["occurrences"] = [
            {"date": event.date.date().isoformat(), "startTime": "25:70"}
        ]
        files[manifest_path] = json.dumps(manifest).encode()
    elif fault in ("invalid-minimum-price", "minimum-free-entry"):
        manifest["occasions"][0]["admission"] = [
            {
                "price": "free" if fault == "minimum-free-entry" else "€23.80",
                "isFrom": True if fault == "minimum-free-entry" else "true",
            }
        ]
        files[manifest_path] = json.dumps(manifest).encode()
    elif fault == "oversized-file":
        files[manifest_path] = b" " * (1024 * 1024 + 1)
    serve_github_publication(local_site, files)
    if fault == "inaccessible-repo":
        local_site.pages["/repos/test/events"] = (404, "{}")
    elif fault in ("manifest-404", "manifest-503"):
        local_site.pages[f"/repos/test/events/contents/{manifest_path}"] = (
            404 if fault == "manifest-404" else 503,
            "{}",
        )
    elif fault in ("symlink", "truncated-tree"):
        path = f"/repos/test/events/git/trees/{'b' * 40}"
        tree = json.loads(local_site.pages[path][1])
        if fault == "symlink":
            tree["tree"][0]["mode"] = "120000"
        else:
            tree["truncated"] = True
        local_site.pages[path] = (200, json.dumps(tree))
    elif fault == "wrong-blob":
        path = f"/repos/test/events/contents/{manifest_path}"
        payload = json.loads(local_site.pages[path][1])
        payload["sha"] = "f" * 40
        local_site.pages[path] = (200, json.dumps(payload))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        main,
        "fetch_all_events",
        lambda **_: {
            "movies_this_week": [],
            "big_events_radar": [event],
            "city_occasions": [],
            "source_outcomes": [FETCHED, PARTIAL]
            if fault == "partial-discovery"
            else [FETCHED],
        },
    )
    monkeypatch.setattr(main, "should_sync", lambda: True)
    monkeypatch.setattr(github_sync, "GITHUB_API_BASE", local_site.url)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPO", "test/events")
    calls = []
    monkeypatch.setattr(main, "backup_run", lambda _: calls.append("backup") or True)

    assert main.run(local=fault == "local-run") is (fault == "local-run")
    assert calls == []
    assert local_site.writes == []
    assert (tmp_path / "output/web_events.json").exists()
    if fault in ("partial-discovery", "local-run"):
        assert local_site.requests == []


@pytest.mark.parametrize(
    "change",
    [
        "same-evidence",
        "single-appointment",
        "same-exclusion-evidence",
        "changed-weekdays",
        "changed-hours",
        "changed-exclusions",
        "missing-evidence",
        "expanded-envelope",
        "already-confirmed",
    ],
)
def test_weekday_schedule_upgrade_requires_unchanged_prior_source_evidence(
    change: str, local_site: LocalSite, tmp_path: Path
) -> None:
    from boringhannover.github_sync import carry_forward_occasions

    now = datetime(2026, 11, 2, 12, tzinfo=BERLIN_TZ)
    end = "12.11.2026" if change == "single-appointment" else "30.11.2026"
    if change == "expanded-envelope":
        end = "07.12.2026"
    raw = f"01.11.2026 bis {end} ab 18:00 bis 22:00 Uhr freitags"
    current_raw = raw
    if change == "changed-weekdays":
        current_raw = raw.replace("freitags", "samstags")
    elif change == "changed-hours":
        current_raw = raw.replace("18:00", "19:00")
    exclusions = ""
    if change in ("same-exclusion-evidence", "changed-exclusions"):
        excluded = "27.11.2026" if change == "same-exclusion-evidence" else "06.11.2026"
        exclusions = f"<strong>Die Veranstaltung findet nicht statt am:</strong><p>{excluded}</p>"
        if change == "same-exclusion-evidence":
            raw += f". Die Veranstaltung findet nicht statt am: {excluded}"
    detail_path = f"{LISTING_PATH}/Weekday-Fest"
    local_site.pages[LISTING_PATH] = (
        200,
        '<article class="interesting-single line-view-content">'
        '<h3 class="interesting-single__title">Weekday Fest</h3>'
        f'<span class="date__duration">01.11.2026 bis {end}</span>'
        '<span class="date__category">Parkbühne Hannover</span>'
        f'<a class="content__read-more" href="{detail_path}">mehr</a></article>',
    )
    local_site.pages[detail_path] = (
        200,
        '<div class="details"><div class="detail-row">'
        '<div class="detail-cell"><p>Termine</p></div>'
        f'<div class="detail-cell"><p>{current_raw}</p>{exclusions}</div></div></div>',
    )

    class LocalCalendar(HannoverFestivalCalendarSource):
        CALENDAR_URL = f"{local_site.url}{LISTING_PATH}"

    (current,) = LocalCalendar().discover_occasions(now=now)
    # The previous parser kept this same source window and wording unparsed.
    prior = replace(
        current,
        start_date=now.replace(day=1).date(),
        end_date=now.replace(day=12 if change == "single-appointment" else 30).date(),
        schedule_confidence="continuous"
        if change == "already-confirmed"
        else "unknown",
        occurrences=(),
        hours_text="" if change == "missing-evidence" else raw,
    )
    data = {
        "movies_this_week": [],
        "big_events_radar": [],
        "city_occasions": [prior],
        "source_outcomes": [FETCHED],
    }
    root = tmp_path / "output"
    export_run(data, root, now=now - timedelta(days=1))
    files = {
        f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
        for path in [root / "web_events.json", root / f"occasions/{prior.slug}.json"]
    }
    if change == "already-confirmed":
        # Legacy records can carry source hours even with a parsed confidence.
        for path, body in files.items():
            record = json.loads(body)
            summary = (
                record["occasions"][0] if "occasions" in record else record["occasion"]
            )
            summary["hoursText"] = raw
            files[path] = json.dumps(record).encode()
    serve_github_publication(local_site, files)
    export_run({**data, "city_occasions": [current]}, root, now=now)
    candidate = {
        path.name: path.read_bytes()
        for path in [root / "web_events.json", root / f"occasions/{prior.slug}.json"]
    }
    with httpx.Client(base_url=local_site.url) as client:
        if change not in (
            "same-evidence",
            "single-appointment",
            "same-exclusion-evidence",
        ):
            # Without matching prior evidence the fresh source facts stand as exported.
            carry_forward_occasions(
                root,
                definitions=[current],
                now=now,
                client=client,
                repo="test/events",
            )
            assert {
                path.name: path.read_bytes()
                for path in [
                    root / "web_events.json",
                    root / f"occasions/{prior.slug}.json",
                ]
            } == candidate
            return
        carry_forward_occasions(
            root, definitions=[current], now=now, client=client, repo="test/events"
        )
    summary = json.loads((root / "web_events.json").read_text())["occasions"][0]
    programme = json.loads((root / f"occasions/{prior.slug}.json").read_text())
    expected_dates = {
        "same-evidence": ["2026-11-06", "2026-11-13", "2026-11-20", "2026-11-27"],
        "single-appointment": ["2026-11-06"],
        "same-exclusion-evidence": ["2026-11-06", "2026-11-13", "2026-11-20"],
    }[change]
    assert summary["startDate"] == expected_dates[0]
    assert summary["endDate"] == expected_dates[-1]
    assert summary["occurrences"] == [
        {"date": day, "startTime": "18:00", "endTime": "22:00"}
        for day in expected_dates
    ]
    assert summary["scheduleConfidence"] == (
        "continuous" if change == "single-appointment" else "discrete"
    )
    assert "sourceStatus" not in summary and "previousStartDate" not in summary
    assert "hoursText" not in summary
    assert programme["occasion"] == summary
    assert programme["meta"] == {"updatedAt": now.strftime("%a %d %b %H:%M")}


@pytest.mark.parametrize(
    "change",
    [
        "rolling-start",
        "rolling-sparse",
        "rolling-sparse-extended",
        "cancelled",
        "cancelled-with-new-date",
        "postponed",
        "rescheduled",
        "rescheduled-outside-window",
        "source-ended",
        "omitted-unknown",
        "omitted-cancelled",
        "cancellation-marker-disappears",
        "unexplained-shift",
        "identity-collision",
        "inventory-overflow",
    ],
)
def test_current_source_evidence_wins_without_reinventing_old_facts(
    change: str,
    known_publication: tuple[OccasionDefinition, Event, dict[str, bytes]],
    local_site: LocalSite,
    tmp_path: Path,
) -> None:
    from boringhannover.github_sync import carry_forward_occasions

    prior, event, files = known_publication
    now = datetime.now(BERLIN_TZ)
    today = now.date()
    current = prior
    definitions = []
    if change == "rolling-start":
        current = replace(prior, start_date=today)
    elif change in ("rolling-sparse", "rolling-sparse-extended"):
        dates = [prior.start_date, today + timedelta(days=4), today + timedelta(days=5)]
        manifest = json.loads(files["web/output/web_events.json"])
        programme = json.loads(files["web/output/occasions/known.json"])
        for row in (manifest["occasions"][0], programme["occasion"]):
            row["scheduleConfidence"] = "discrete"
            row["occurrences"] = [{"date": day.isoformat()} for day in dates]
        files["web/output/web_events.json"] = json.dumps(manifest).encode()
        files["web/output/occasions/known.json"] = json.dumps(programme).encode()
        remaining = dates[1:] + (
            [today + timedelta(days=14)] if change == "rolling-sparse-extended" else []
        )
        current = replace(
            prior,
            start_date=dates[1],
            end_date=remaining[-1],
            schedule_confidence="discrete",
            occurrences=tuple(Occurrence(day) for day in remaining),
        )
    elif change in ("cancelled", "postponed"):
        current = replace(prior, source_status=change)
    elif change == "cancelled-with-new-date":
        current = replace(
            prior, source_status="cancelled", start_date=today + timedelta(days=1)
        )
    elif change in ("rescheduled", "rescheduled-outside-window"):
        offset = 2 if change == "rescheduled" else 31
        current = replace(
            prior,
            start_date=today + timedelta(days=offset),
            end_date=today + timedelta(days=offset + 1),
            source_status="rescheduled",
            previous_start_date=prior.start_date,
        )
    elif change == "source-ended":
        current = replace(prior, end_date=today - timedelta(days=1))
    elif change == "unexplained-shift":
        current = replace(prior, start_date=today + timedelta(days=1))
    elif change == "identity-collision":
        current = replace(prior, id="test:different-identity")
    elif change == "cancellation-marker-disappears":
        current = replace(prior, source_status=None)
        manifest = json.loads(files["web/output/web_events.json"])
        programme = json.loads(files["web/output/occasions/known.json"])
        manifest["occasions"][0]["sourceStatus"] = "cancelled"
        programme["occasion"]["sourceStatus"] = "cancelled"
        files["web/output/web_events.json"] = json.dumps(manifest).encode()
        files["web/output/occasions/known.json"] = json.dumps(programme).encode()
    if not change.startswith("omitted-"):
        definitions = [current]
    else:
        manifest = json.loads(files["web/output/web_events.json"])
        programme = json.loads(files["web/output/occasions/known.json"])
        for row in (manifest["occasions"][0], programme["occasion"]):
            if change == "omitted-unknown":
                row["scheduleConfidence"] = "unknown"
            else:
                row["sourceStatus"] = "cancelled"
        files["web/output/web_events.json"] = json.dumps(manifest).encode()
        files["web/output/occasions/known.json"] = json.dumps(programme).encode()
    if change == "inventory-overflow":
        definitions = [
            replace(
                prior,
                id=f"test:new-{index}",
                slug=f"new-{index}",
                name=f"Different festival {index}",
                source_url=f"https://example.com/new-{index}",
            )
            for index in range(100)
        ]
    serve_github_publication(local_site, files)
    root = tmp_path / "candidate"
    export_run(
        {
            "movies_this_week": [],
            "big_events_radar": [event],
            "city_occasions": definitions,
            "source_outcomes": [FETCHED],
        },
        root,
        now=now,
    )
    with httpx.Client(base_url=local_site.url) as client:
        if change in ("identity-collision", "inventory-overflow"):
            before = (root / "web_events.json").read_bytes()
            with pytest.raises(ValueError, match=r"conflict|exceeds"):
                carry_forward_occasions(
                    root,
                    definitions=definitions,
                    now=now,
                    client=client,
                    repo="test/events",
                )
            assert (root / "web_events.json").read_bytes() == before
            return
        carry_forward_occasions(
            root, definitions=definitions, now=now, client=client, repo="test/events"
        )
    data = json.loads((root / "web_events.json").read_text())
    if change == "rescheduled-outside-window":
        assert data["occasions"] == []
        return
    (summary,) = data["occasions"]
    assert summary["id"] == prior.id
    assert summary["slug"] == prior.slug
    assert summary["sourceUrl"] == prior.source_url
    if change == "source-ended":
        assert summary["endDate"] == current.end_date.isoformat()
        assert summary["status"] == "ended"
    assert (
        summary["startDate"]
        == (
            current.start_date
            if change in ("rescheduled", "cancelled-with-new-date", "unexplained-shift")
            else prior.start_date
        ).isoformat()
    )
    if change in ("cancelled", "postponed", "rescheduled"):
        assert summary["sourceStatus"] == change
    if change == "cancelled-with-new-date":
        assert summary["sourceStatus"] == "cancelled"
    if change == "rescheduled":
        assert summary["previousStartDate"] == prior.start_date.isoformat()
    if change == "omitted-unknown":
        assert summary["scheduleConfidence"] == "unknown"
        assert "occurrences" not in summary
    if change in ("omitted-cancelled", "cancellation-marker-disappears"):
        assert summary["sourceStatus"] == "cancelled"
    programme = json.loads((root / summary["programmePath"]).read_text())
    assert programme["occasion"] == summary
    if change.startswith("omitted-") or change in (
        "rolling-start",
        "cancellation-marker-disappears",
    ):
        assert (
            programme["meta"]
            == json.loads(files["web/output/occasions/known.json"])["meta"]
        )


@pytest.mark.parametrize(
    ("clock", "end", "appointments", "expected"),
    [
        ("2026-10-25T00:30:00+00:00", "2026-10-25", None, True),
        ("2026-10-25T23:30:00+00:00", "2026-10-25", None, True),
        ("2026-12-31T22:30:00+00:00", "2026-12-31", None, True),
        ("2026-12-31T23:30:00+00:00", "2026-12-31", None, True),
        ("2026-11-02T12:00:00+01:00", "2026-11-07", (-1,), False),
        ("2026-11-02T12:00:00+01:00", "2026-11-07", (-1, 1), True),
        ("2026-03-29T21:59:00+00:00", "2026-03-22", None, True),
        ("2026-03-29T22:00:00+00:00", "2026-03-22", None, False),
        ("2026-10-25T22:59:00+00:00", "2026-10-18", (-7,), True),
        ("2026-10-25T23:00:00+00:00", "2026-10-18", (-8,), False),
        ("2027-01-01T22:59:00+00:00", "2026-12-25", None, True),
        ("2027-01-01T23:00:00+00:00", "2026-12-25", None, False),
    ],
    ids=[
        "dst-final-day",
        "dst-next-berlin-day",
        "year-final-day",
        "year-next-berlin-day",
        "sparse-appointments-exhausted",
        "sparse-only-confirmed-date-survives",
        "spring-dst-retained-seventh-date",
        "spring-dst-expired-eighth-date",
        "autumn-dst-sparse-retained-seventh-date",
        "autumn-dst-sparse-expired-eighth-date",
        "new-year-retained-seventh-date",
        "new-year-expired-eighth-date",
    ],
)
def test_carry_forward_obeys_berlin_dates_and_confirmed_sparse_appointments(
    clock: str,
    end: str,
    appointments: tuple[int, ...] | None,
    expected: bool,
    local_site: LocalSite,
    tmp_path: Path,
) -> None:
    from boringhannover.github_sync import carry_forward_occasions

    now = datetime.fromisoformat(clock)
    today = now.astimezone(BERLIN_TZ).date()
    end_date = date.fromisoformat(end)
    prior_time = min(
        (now.astimezone(BERLIN_TZ) - timedelta(days=2)).replace(hour=12),
        datetime.combine(end_date, datetime.min.time(), tzinfo=BERLIN_TZ),
    )
    occasion = OccasionDefinition(
        id="test:clock",
        slug="clock",
        name="Clock festival",
        kind="festival",
        start_date=min(today - timedelta(days=3), end_date - timedelta(days=1)),
        end_date=end_date,
        location="Hannover",
        source_url="https://example.com/clock",
        description="Clock fixture.",
        schedule_confidence="discrete" if appointments is not None else "continuous",
        occurrences=tuple(
            Occurrence(today + timedelta(days=offset)) for offset in appointments or ()
        ),
    )
    root = tmp_path / "output"
    export_run(
        {
            "movies_this_week": [],
            "big_events_radar": [],
            "city_occasions": [occasion],
            "source_outcomes": [],
        },
        root,
        now=prior_time,
    )
    files = {
        f"web/output/{path.relative_to(root).as_posix()}": path.read_bytes()
        for path in [root / "web_events.json", root / "occasions/clock.json"]
    }
    serve_github_publication(local_site, files)
    # If the branch advances between requests, only the pinned responses are coherent.
    for path, value in list(local_site.pages.items()):
        if "/contents/" in path:
            local_site.pages[f"{path}?ref={'a' * 40}"] = value
            local_site.pages[path] = (200, '{"branch":"advanced"}')
    export_run(
        {
            "movies_this_week": [],
            "big_events_radar": [],
            "city_occasions": [],
            "source_outcomes": [],
        },
        root,
        now=now,
    )
    with httpx.Client(base_url=local_site.url) as client:
        carry_forward_occasions(
            root, definitions=[], now=now, client=client, repo="test/events"
        )
    data = json.loads((root / "web_events.json").read_text())
    assert bool(data["occasions"]) is expected
    if expected:
        (summary,) = data["occasions"]
        assert summary["startDate"] == occasion.start_date.isoformat()
        assert summary["endDate"] == end
        assert "imageUrl" not in summary
        assert summary["status"] == (
            "ended" if today > end_date else occasion.status_on(today)
        )
        if appointments is not None:
            assert summary["occurrences"] == [
                {"date": occurrence.date.isoformat()}
                for occurrence in occasion.occurrences
                if today > end_date or occurrence.date >= today
            ]
        retained = json.loads((root / "occasions/clock.json").read_text())
        assert (
            retained["meta"]
            == json.loads(files["web/output/occasions/clock.json"])["meta"]
        )


# Rows are titles, or (title, metadata overrides); "time" also sets the hour.
GALA = "Known festival gala"
CANCELLED_GALA = "Known festival gala \u2013 ABGESAGT"
POSTPONED_GALA = "Known festival gala \u2013 VERSCHOBEN"


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        # ZAG renamed the row in place when it cancelled (#165 review).
        pytest.param(
            [GALA],
            [CANCELLED_GALA],
            [(CANCELLED_GALA, "cancelled")],
            id="cancellation-in-title-replaces-the-performance",
        ),
        # A marker that disappears again is not proof of reinstatement (#26).
        pytest.param(
            [CANCELLED_GALA],
            [GALA],
            [(GALA, "cancelled")],
            id="vanished-marker-keeps-the-cancellation",
        ),
        # A newer cancellation replaces an older postponement (#165 review).
        pytest.param(
            [POSTPONED_GALA],
            [CANCELLED_GALA],
            [(CANCELLED_GALA, "cancelled")],
            id="cancellation-replaces-an-earlier-postponement",
        ),
        # LUX states the cancellation outside the title and drops the start
        # time; URL, date, venue and act still identify the performance.
        pytest.param(
            [GALA],
            [(GALA, {"status": "cancelled", "time_confidence": FALLBACK_TIME})],
            [(GALA, "cancelled")],
            id="notice-without-start-time-replaces-the-performance",
        ),
        # Weltspiele falls back to one programme URL for every act. A
        # different act on the same date is not an edit of the cancelled one
        # (#165 review).
        pytest.param(
            [("DJ A", {"status": "cancelled"})],
            ["DJ B"],
            [("DJ A", "cancelled"), ("DJ B", "unknown")],
            id="different-act-on-a-shared-url-is-not-merged",
        ),
        # Two known showtimes share URL and title; only the evening one is
        # cancelled. The matinee is settled exactly first (#165 review).
        pytest.param(
            [(GALA, {"time": "14:00"}), GALA],
            [(GALA, {"time": "14:00"}), CANCELLED_GALA],
            [(GALA, "unknown"), (CANCELLED_GALA, "cancelled")],
            id="cancelled-showtime-replaces-only-its-performance",
        ),
        # Two prior rows of the same act, one without a time: either could
        # be the one renamed, so the new row is kept beside both.
        pytest.param(
            [GALA, (GALA, {"time_confidence": FALLBACK_TIME})],
            [CANCELLED_GALA],
            [(GALA, "unknown"), (GALA, "unknown"), (CANCELLED_GALA, "cancelled")],
            id="ambiguous-edit-is-not-merged",
        ),
        # Different acts sharing URL, date and time: the title decides.
        pytest.param(
            [GALA, "Known festival matinee"],
            [CANCELLED_GALA],
            [(CANCELLED_GALA, "cancelled"), ("Known festival matinee", "unknown")],
            id="edit-follows-the-matching-act",
        ),
    ],
)
def test_carried_programme_follows_a_renamed_performance(
    first: list[str | tuple[str, dict[str, str]]],
    second: list[str | tuple[str, dict[str, str]]],
    expected: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    local_github: LocalGitHub,
    tmp_path: Path,
) -> None:
    """Two real runs: the occasion is carried forward while its row changes title."""
    now = datetime.now(BERLIN_TZ)
    show = now.replace(hour=20, minute=0, second=0, microsecond=0) + timedelta(days=1)
    occasion = OccasionDefinition(
        id="test:known",
        slug="known",
        name="Known festival",
        kind="festival",
        start_date=now.date(),
        end_date=(now + timedelta(days=5)).date(),
        location="Hannover",
        source_url="https://example.com/known",
        description="A known festival.",
        schedule_confidence="continuous",
    )

    def performances(rows: list[str | tuple[str, dict[str, str]]]) -> list[Event]:
        events = []
        for row in rows:
            title, extra = row if isinstance(row, tuple) else (row, {})
            metadata: dict[str, str | int | list[str]] = {
                "occasion_id": occasion.id,
                "time": "20:00",
                "time_confidence": CONFIRMED_TIME,
                **extra,
            }
            hour, minute = (int(part) for part in str(metadata["time"]).split(":"))
            events.append(
                Event(
                    title=title,
                    date=show.replace(hour=hour, minute=minute),
                    venue="ZAG Arena",
                    url="https://example.com/gala",
                    category="radar",
                    metadata=metadata,
                )
            )
        return events

    other = Event(
        title="Unrelated concert",
        date=show,
        venue="Venue",
        url="https://example.com/unrelated",
        category="radar",
    )
    run: dict[str, object] = {
        "movies_this_week": [],
        "big_events_radar": [other, *performances(first)],
        "city_occasions": [occasion],
        "source_outcomes": [FETCHED, DISCOVERED_ONE],
    }
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "fetch_all_events", lambda **_: run)
    monkeypatch.setattr(main, "should_sync", lambda: True)
    monkeypatch.setattr(main, "backup_run", lambda _: True)
    assert main.run()
    # Second scrape: the calendar no longer lists the occasion, so it is
    # carried forward, and the venue has renamed its row.
    run["city_occasions"] = []
    run["source_outcomes"] = [FETCHED, DISCOVERED]
    run["big_events_radar"] = [other, *performances(second)]
    assert main.run()

    retained = json.loads((tmp_path / "output/occasions/known.json").read_text())
    assert [(row["title"], row["status"]) for row in retained["programme"]] == expected
    assert retained["occasion"]["programmeCount"] == len(expected)
    manifest = json.loads((tmp_path / "output/web_events.json").read_text())
    assert [row["title"] for row in manifest["concerts"]] == ["Unrelated concert"]


def _advent(count: int, start: int = 0) -> list[OccasionDefinition]:
    """Markets as full as a real listing makes them: daily hours and prose."""
    first = date(2026, 11, 23)
    days = [first + timedelta(days=offset) for offset in range(30)]
    return [
        OccasionDefinition(
            id=f"test:market-{number}",
            slug=f"market-{number}",
            name=f"Weihnachtsmarkt {number}",
            kind="market",
            start_date=days[0],
            end_date=days[-1],
            location="Hannover",
            source_url=f"https://example.com/market-{number}",
            description="Glühwein, Kunsthandwerk und Musik. " * 7,
            schedule_confidence="continuous",
            occurrences=tuple(
                Occurrence(day, start_time="11:00", end_time="21:00") for day in days
            ),
        )
        for number in range(start, start + count)
    ]


@pytest.mark.parametrize(
    ("fresh", "carried", "accepted", "warned"),
    [
        (79, 0, True, False),
        (79, 1, True, True),
        (100, 0, True, True),
        (99, 1, True, True),
        (101, 0, False, True),
        (100, 1, False, True),
    ],
)
def test_occasion_limit_counts_fresh_and_carried_and_warns_at_80_percent(
    fresh: int,
    carried: int,
    accepted: bool,
    warned: bool,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The boundary behind MAX_OCCASIONS, and the notice before it (#153)."""
    now = datetime(2026, 11, 24, 10, 0, tzinfo=BERLIN_TZ)

    def export(definitions: list[OccasionDefinition], root: Path) -> None:
        export_run(
            {
                "movies_this_week": [],
                "big_events_radar": [],
                "city_occasions": definitions,
                "source_outcomes": [],
            },
            root,
            now=now,
        )

    export(_advent(carried, start=fresh), tmp_path / "prior")
    prior = {
        f"test:{path.stem}": json.loads(path.read_text(encoding="utf-8"))
        for path in (tmp_path / "prior").glob("occasions/*.json")
    }
    definitions = _advent(fresh)
    root = tmp_path / "output"
    caplog.clear()
    caplog.set_level("INFO", logger="boringhannover")
    export(definitions, root)

    if accepted:
        assert reconcile_occasions(root, prior, definitions=definitions, now=now) == []
        manifest = (root / "web_events.json").read_bytes()
        assert len(json.loads(manifest)["occasions"]) == fresh + carried
        # The count binds long before the reader's size budgets do.
        files = [manifest, *(p.read_bytes() for p in root.glob("occasions/*.json"))]
        assert len(manifest) < _MAX_FILE_BYTES / 2
        assert sum(map(len, files)) < _MAX_PUBLICATION_BYTES / 4
    else:
        with pytest.raises(ValueError, match="exceeds read budget"):
            reconcile_occasions(root, prior, definitions=definitions, now=now)

    notices = [
        record
        for record in caplog.records
        if record.message.startswith("Occasion inventory")
    ]
    assert notices[0].args == ("exported", fresh, 100)
    assert any(record.levelname == "WARNING" for record in notices) is warned
