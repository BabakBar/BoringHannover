"""A venue a run cannot read keeps its published listings.

Real aggregation, export, reconciliation and Git commits; only the venues are
stand-ins.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar

import pytest

from boringhannover import aggregator, main, source_outcomes, sources
from boringhannover.aggregator import fetch_all_events
from boringhannover.carry_forward import unread_sources
from boringhannover.constants import BERLIN_TZ
from boringhannover.event_time import CONFIRMED_TIME, FALLBACK_TIME
from boringhannover.github_sync import WEB_EVENTS_REPO_PATH, publish_web_data
from boringhannover.models import Event
from boringhannover.occasions import OccasionDefinition
from boringhannover.output import export_run
from boringhannover.sources.base import BaseSource


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from boringhannover.github_sync import Publication
    from conftest import LocalGitHub


# Monday noon. The 14-day window reaches into the next year.
NOW = datetime(2026, 12, 28, 12, 0, tzinfo=BERLIN_TZ)
BEFORE = NOW - timedelta(days=2)


def _at(days: int, hour: int = 20, *, now: datetime = NOW) -> datetime:
    return (now + timedelta(days=days)).replace(hour=hour, minute=0)


def _concert(
    title: str,
    when: datetime,
    *,
    venue: str = "Venue",
    timed: bool = True,
    **metadata: str,
) -> Event:
    stated = (
        {"time": f"{when:%H:%M}", "time_confidence": CONFIRMED_TIME}
        if timed
        else {"time_confidence": FALLBACK_TIME}
    )
    return Event(
        title=title,
        date=when,
        venue=venue,
        url=f"https://example.com/{title.split()[0].casefold()}",
        category="radar",
        metadata={**stated, **metadata},
    )


def _movie(title: str, when: datetime) -> Event:
    return Event(
        title=title,
        date=when,
        venue="Cinema",
        url="https://example.com/film",
        category="movie",
    )


def _source(
    *events: Event,
    state: str = "success",
    own: tuple[OccasionDefinition, ...] = (),
) -> type[BaseSource]:
    """A venue that lists ``events``, or fails to in the way ``state`` names."""

    class Venue(BaseSource):
        source_name = "Venue"
        source_type = "concert"
        enabled: ClassVar[bool] = state != "disabled"
        occasions: ClassVar[tuple[OccasionDefinition, ...]] = own

        def fetch(self, *, now: datetime) -> list[Event]:
            if state == "failed":
                raise ConnectionError("venue unreachable")
            if state == "partial":
                self.note_incomplete("page 2 failed")
            if state == "empty":
                return []
            return [replace(event, metadata=dict(event.metadata)) for event in events]

    return Venue


def _publish(
    out: Path,
    venues: Mapping[str, type[BaseSource]] | None,
    *,
    now: datetime = NOW,
) -> Publication:
    data = fetch_all_events(venues, now=now)

    def export() -> None:
        export_run(data, out, now=now)

    export()
    return publish_web_data(
        out,
        refresh=export,
        definitions=data["city_occasions"],
        now=now,
        events=data["big_events_radar"],
        unread=unread_sources(data["source_outcomes"]),
    )


def _published(github: LocalGitHub) -> dict:
    return json.loads(github.files()[WEB_EVENTS_REPO_PATH])


def _concerts(github: LocalGitHub) -> list[str]:
    return [row["title"] for row in _published(github)["concerts"]]


def _films(github: LocalGitHub) -> list[str]:
    return [
        row["title"] for day in _published(github)["movies"] for row in day["movies"]
    ]


@pytest.mark.parametrize(
    ("state", "concerts", "films"),
    [
        ("failed", ["Known", "Other"], ["Old Film"]),
        ("empty", ["Known", "Other"], ["Old Film"]),
        ("partial", ["Known", "Fresh", "Other"], ["Old Film", "New Film"]),
        ("success", ["Fresh", "Other"], ["New Film"]),
        ("disabled", ["Other"], []),
        ("unregistered", ["Other"], []),
    ],
)
def test_only_a_source_that_was_not_read_keeps_its_published_rows(
    local_github: LocalGitHub,
    tmp_path: Path,
    state: str,
    concerts: list[str],
    films: list[str],
) -> None:
    other = _source(_concert("Other", _at(3)))
    assert _publish(
        tmp_path,
        {
            "lux": _source(_concert("Known", _at(1))),
            "astor": _source(_movie("Old Film", _at(1, 18))),
            "other": other,
        },
    ).published
    assert {
        row["sourceId"]
        for row in [
            *_published(local_github)["concerts"],
            *_published(local_github)["movies"][0]["movies"],
        ]
    } == {"lux", "astor", "other"}

    second = {
        "lux": _source(_concert("Fresh", _at(2)), state=state),
        "astor": _source(_movie("New Film", _at(2, 18)), state=state),
        "other": other,
    }
    if state == "unregistered":
        second = {"other": other}
    result = _publish(tmp_path, second)

    assert (_concerts(local_github), _films(local_github)) == (concerts, films)
    carried = state in ("failed", "empty", "partial")
    assert result.carried == ({"lux", "astor"} if carried else frozenset())


def test_carried_rows_are_what_a_successful_read_would_publish(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    """Today's started rows drop, untimed ones stay, and New Year drops the year."""
    year_end = datetime(2027, 1, 1, 12, 0, tzinfo=BERLIN_TZ)
    concerts = [
        _concert("Yesterday", _at(-1, now=year_end)),
        _concert("Untimed", _at(0, now=year_end), timed=False),
        _concert("Started", _at(0, 11, now=year_end)),
        _concert("Starting", _at(0, 12, now=year_end)),
        _concert("Tonight", _at(0, 19, now=year_end)),
        _concert("Next week", _at(6, now=year_end)),
    ]
    films = [
        _movie("Yesterday film", _at(-1, now=year_end)),
        _movie("Started film", _at(0, 11, now=year_end)),
        _movie("Tonight film", _at(0, 19, now=year_end)),
        _movie("Next film", _at(3, now=year_end)),
    ]
    venues = {"lux": _source(*concerts), "astor": _source(*films)}
    assert _publish(tmp_path, venues, now=datetime(2026, 12, 30, 9, tzinfo=BERLIN_TZ))
    before = _published(local_github)
    assert before["concerts"][-1]["date"] == "7 Jan 2027"

    _publish(tmp_path, venues, now=year_end)
    read = _published(local_github)
    local_github.commit({WEB_EVENTS_REPO_PATH: json.dumps(before).encode()})
    down = {name: _source(state="failed") for name in venues}
    _publish(tmp_path, down, now=year_end)
    carried = _published(local_github)

    assert [row["title"] for row in carried["concerts"]] == [
        "Starting",
        "Tonight",
        "Untimed",
        "Next week",
    ]
    assert carried["concerts"][-1]["date"] == "7 Jan"
    assert carried["concerts"] == read["concerts"]
    assert carried["movies"] == read["movies"]


def test_a_carried_row_leaves_when_its_date_has_passed(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    """The last read stated it at most 14 days ahead, so that bounds its life."""
    read = _source(_concert("Far", _at(14)), _concert("Too far", _at(15)))
    _publish(tmp_path, {"lux": read})
    assert _concerts(local_github) == ["Far"]
    other = _source(_concert("Other", _at(20)))
    down = {"lux": _source(state="failed"), "other": other}

    for days in (1, 13, 14):
        _publish(tmp_path, down, now=NOW + timedelta(days=days))
        assert "Far" in _concerts(local_github)
    _publish(tmp_path, down, now=NOW + timedelta(days=15))
    assert _concerts(local_github) == ["Other"]


def test_a_carried_row_never_repeats_a_listing(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    gala = OccasionDefinition(
        id="test:gala",
        slug="gala",
        name="Gala",
        kind="festival",
        start_date=NOW.date(),
        end_date=(NOW + timedelta(days=5)).date(),
        location="Hannover",
        source_url="https://example.com/gala",
        description="A gala.",
    )
    _publish(
        tmp_path,
        {
            "lux": _source(
                _concert("Matinee", _at(1, 11), venue="Capitol Hannover"),
                _concert("Same Band", _at(1), venue="Capitol Hannover"),
                _concert("Winter Ball", _at(2)),
            )
        },
    )

    _publish(
        tmp_path,
        {
            "lux": _source(state="failed"),
            "other": _source(
                _concert("Matinee", _at(1, 15), venue="Capitol Hannover"),
                _concert("SAME BAND - ausverkauft", _at(1), venue="Capitol"),
            ),
            "gala": _source(
                _concert("Winter Ball", _at(2), occasion_id=gala.id), own=(gala,)
            ),
        },
    )

    assert [
        (row["title"], row["time"]) for row in _published(local_github)["concerts"]
    ] == [
        ("Matinee", "11:00"),
        ("Matinee", "15:00"),
        ("SAME BAND - ausverkauft", "20:00"),
    ]
    programme = json.loads(local_github.files()["web/output/occasions/gala.json"])
    assert [row["title"] for row in programme["programme"]] == ["Winter Ball"]


def test_a_partial_read_that_edits_a_row_replaces_it(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    _publish(tmp_path, {"lux": _source(_concert("Act", _at(1)))})
    cancelled = _concert("Act - ABGESAGT", _at(1), timed=False)

    result = _publish(tmp_path, {"lux": _source(cancelled, state="partial")})

    assert _concerts(local_github) == ["Act - ABGESAGT"]
    assert result.carried == frozenset()


def test_rows_published_without_a_source_are_not_carried(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    venues = {
        "lux": _source(_concert("Legacy", _at(1))),
        "astor": _source(_movie("Legacy film", _at(1))),
    }
    _publish(tmp_path, venues)
    manifest = _published(local_github)
    for row in [*manifest["concerts"], *manifest["movies"][0]["movies"]]:
        del row["sourceId"]
    local_github.commit({WEB_EVENTS_REPO_PATH: json.dumps(manifest).encode()})

    result = _publish(
        tmp_path,
        {
            "lux": _source(state="failed"),
            "astor": _source(state="failed"),
            "other": _source(_concert("Other", _at(2))),
        },
    )

    assert result.published
    assert result.carried == frozenset()
    assert (_concerts(local_github), _films(local_github)) == (["Other"], [])


def test_a_run_that_carries_the_same_rows_again_commits_nothing(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    other = _source(_concert("Other", _at(1)), _movie("Film", _at(1)))
    _publish(
        tmp_path,
        {
            "lux": _source(_concert("Known", _at(1)), _movie("Lux film", _at(1))),
            "other": other,
        },
    )
    venues = {"lux": _source(state="failed"), "other": other}
    first = _publish(tmp_path, venues, now=NOW + timedelta(minutes=5))
    head = local_github.head()

    second = _publish(tmp_path, venues, now=NOW + timedelta(minutes=10))

    assert (first.carried, second.carried) == ({"lux"}, {"lux"})
    assert not second.changed
    assert local_github.head() == head
    # At one start time the rows a run read come before the carried ones.
    assert _concerts(local_github) == ["Other", "Known"]


def test_a_retry_carries_from_the_commit_it_publishes_on(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    _publish(tmp_path, {"lux": _source(_concert("Known", _at(1)))})
    manifest = _published(local_github)
    manifest["concerts"][0]["title"] = "Known, moved"

    def another_writer() -> None:
        local_github.commit({WEB_EVENTS_REPO_PATH: json.dumps(manifest).encode()})

    local_github.before["PATCH", "/repos/test/events/git/refs/heads/master"] = (
        another_writer
    )

    result = _publish(
        tmp_path,
        {
            "lux": _source(state="failed"),
            "other": _source(_concert("Other", _at(2))),
        },
    )

    assert result.published
    assert _concerts(local_github) == ["Known, moved", "Other"]


def test_the_sources_of_a_module_that_fails_to_import_keep_their_rows(
    local_github: LocalGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = _source(_concert("Other", _at(2)))
    _publish(
        tmp_path,
        {"astor_hannover": _source(_movie("Film", _at(1))), "other": other},
    )
    # The broken module never registered, so the registry lacks its source.
    monkeypatch.setattr(aggregator, "get_all_sources", lambda: {"other": other})
    monkeypatch.setattr(
        sources, "IMPORT_FAILURES", {"cinema.astor": SyntaxError("invalid syntax")}
    )

    result = _publish(tmp_path, None)

    assert result.carried == {"astor_hannover"}
    assert _films(local_github) == ["Film"]


def test_every_registered_name_can_be_read_from_its_module() -> None:
    """A failed import leaves only the file to say which sources went unread."""
    registry = sources.get_all_sources()
    for name, source_cls in registry.items():
        module = source_cls.__module__.removeprefix("boringhannover.sources.")
        assert name in sources.declared_sources(module), name


def test_the_receipt_dates_each_degraded_source_until_it_is_read_again(
    local_github: LocalGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whole runs: publication, refusal and receipt through main.run."""
    now = datetime.now(BERLIN_TZ)
    lux = _concert("Known", _at(2, now=now))
    other = _concert("Other", _at(3, now=now))
    venues: dict[str, type[BaseSource]] = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(source_outcomes, "CRITICAL_DISCOVERY", frozenset())
    monkeypatch.setattr(
        main,
        "fetch_all_events",
        lambda **kwargs: fetch_all_events(venues, **kwargs),
    )
    monkeypatch.setattr(main, "backup_run", lambda _: True)

    def run(lux_state: str, other_state: str = "success") -> list[tuple[str, str]]:
        venues.update(
            {
                "lux": _source(lux, state=lux_state),
                "other": _source(other, state=other_state),
                # Lists nothing and never did, so it is merely quiet.
                "quiet": _source(state="empty"),
            }
        )
        assert main.run() is (other_state == "success")
        return [
            (row["source"], row["state"])
            for row in local_github.receipt()["degraded"]  # type: ignore[union-attr]
        ]

    def since() -> list[str]:
        return [row["since"] for row in local_github.receipt()["degraded"]]  # type: ignore[union-attr]

    assert run("success") == []
    assert run("empty") == [("lux", "empty")]
    started = since()
    assert started == [local_github.receipt()["startedAt"]]

    # Nothing fresh at all is still refused, with rows that could be carried.
    head = local_github.head()
    assert run("empty", "failed") == [("lux", "empty"), ("other", "failed")]
    assert local_github.head() == head
    assert local_github.receipt()["problem"] == "sources were not read completely"
    assert since()[0] == started[0]

    assert run("failed") == [("lux", "failed")]
    assert since() == started
    assert "venue unreachable" not in json.dumps(local_github.receipt())
    assert _concerts(local_github) == ["Known", "Other"]

    assert run("success") == []
    assert run("partial") == [("lux", "partial")]
    assert since() != started


def test_dates_far_from_the_publication_are_not_revived(
    local_github: LocalGitHub, tmp_path: Path
) -> None:
    """A movie day names no year: the window decides what a month can mean."""
    _publish(tmp_path, {"astor": _source(_movie("Film", _at(1)))})
    manifest = _published(local_github)
    manifest["movies"][0]["date"] = date(2026, 6, 1).strftime("%d.%m")
    local_github.commit({WEB_EVENTS_REPO_PATH: json.dumps(manifest).encode()})

    result = _publish(
        tmp_path,
        {
            "astor": _source(state="failed"),
            "other": _source(_concert("Other", _at(2))),
        },
    )

    assert result.carried == frozenset()
    assert _films(local_github) == []


@pytest.mark.parametrize(
    ("title", "venue"),
    [("Concert", "Hannover"), ("???", "Venue")],
    ids=["venue-named-after-the-city", "title-without-words"],
)
def test_a_partial_read_never_doubles_a_row_it_read(
    local_github: LocalGitHub, tmp_path: Path, title: str, venue: str
) -> None:
    listed = _concert("Act", _at(1), venue=venue)
    listed.title = title
    _publish(tmp_path, {"lux": _source(listed)})

    _publish(tmp_path, {"lux": _source(listed, state="partial")})

    assert _concerts(local_github) == [title]
