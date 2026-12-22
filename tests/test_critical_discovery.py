"""A run must observe every critical occasion discovery before it may publish (#137).

A discovery adapter that never runs (its module failed to import, or it was
never registered) leaves no outcome at all. Without an expected set, the
publication gate cannot tell that apart from a calendar with nothing on.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from boringhannover import aggregator, sources
from boringhannover.aggregator import fetch_all_events
from boringhannover.constants import BERLIN_TZ
from boringhannover.models import Event
from boringhannover.occasions import OccasionDefinition, collect_occasion_definitions
from boringhannover.source_outcomes import (
    CRITICAL_DISCOVERY,
    SourceOutcome,
    publication_refusal,
)
from boringhannover.sources import base
from boringhannover.sources.base import BaseSource


NOW = datetime(2026, 11, 24, 12, 0, tzinfo=BERLIN_TZ)


class Venue(BaseSource):
    """A healthy venue, so the run always has something to publish."""

    source_name = "Venue"
    source_type = "concert"

    def fetch(self, *, now: datetime) -> list[Event]:
        return [
            Event(
                title="Concert",
                date=NOW + timedelta(days=1),
                venue="Venue",
                url="https://example.com/concert",
                category="radar",
            )
        ]


class Calendar(BaseSource):
    """Stands in for a critical calendar that read its listing and found nothing."""

    source_name = "Calendar"
    source_type = "festival"

    def fetch(self, *, now: datetime) -> list[Event]:
        return []

    def discover_occasions(self, *, now: datetime) -> list[OccasionDefinition]:
        return []


class SwitchedOff(Calendar):
    enabled = False


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aggregator, "SCRAPE_DELAY_SECONDS", 0)
    # Discovery mutates the process-wide registry; give each test a copy.
    monkeypatch.setattr(base, "_REGISTRY", dict(base._REGISTRY))
    monkeypatch.setattr(sources, "IMPORT_FAILURES", {})


def test_production_expects_both_hannover_calendars() -> None:
    assert (
        frozenset({"hannover_festival_calendar", "hannover_christmas_calendar"})
        == CRITICAL_DISCOVERY
    )
    assert sources.get_all_sources().keys() >= CRITICAL_DISCOVERY


def test_every_critical_calendar_observed_publishes() -> None:
    result = fetch_all_events(
        sources={"venue": Venue} | dict.fromkeys(CRITICAL_DISCOVERY, Calendar),
        now=NOW,
    )
    # A complete empty discovery is an observation, and publishable.
    assert publication_refusal(result) is None


def test_a_removed_critical_calendar_refuses_publication() -> None:
    result = fetch_all_events(
        sources={"venue": Venue, "hannover_festival_calendar": Calendar},
        now=NOW,
    )
    assert publication_refusal(result) == (
        "missing critical occasion discovery: hannover_christmas_calendar"
    )


def test_a_disabled_critical_calendar_publishes_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    result = fetch_all_events(
        sources={
            "venue": Venue,
            "hannover_festival_calendar": Calendar,
            "hannover_christmas_calendar": SwitchedOff,
        },
        now=NOW,
    )
    assert str(result["source_outcomes"][-1]) == (
        "hannover_christmas_calendar discover_occasions: disabled, 0 usable, "
        "completion unknown (enabled = False)"
    )
    assert publication_refusal(result) is None
    assert "Critical occasion discovery hannover_christmas_calendar is disabled" in (
        caplog.text
    )


def test_a_failed_import_is_reported_and_named_in_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The broken module never registered, so the registry lacks its source.
    monkeypatch.setattr(
        aggregator,
        "get_all_sources",
        lambda: {"venue": Venue, "hannover_festival_calendar": Calendar},
    )
    sources.IMPORT_FAILURES["festivals.hannover_christmas"] = SyntaxError(
        "invalid syntax"
    )
    result = fetch_all_events(now=NOW)
    assert str(result["source_outcomes"][0]) == (
        "festivals.hannover_christmas import: failed, 0 usable, completion "
        "incomplete (SyntaxError: invalid syntax)"
    )
    assert publication_refusal(result) == (
        "missing critical occasion discovery: hannover_christmas_calendar "
        "(festivals.hannover_christmas import: failed, 0 usable, completion "
        "incomplete (SyntaxError: invalid syntax))"
    )


def test_a_broken_ordinary_module_stays_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Import failures are recorded per module; the others still load."""
    real_import = sources.importlib.import_module
    broken = "boringhannover.sources.concerts.broncos"

    def import_module(name: str) -> object:
        if name == broken:
            raise SyntaxError("invalid syntax")
        return real_import(name)

    monkeypatch.setattr(sources.importlib, "import_module", import_module)
    discovered = sources.discover_sources()
    # Every other module still imports; only the broken one is recorded.
    modules = sum(
        1
        for path in sources.Path(sources.__file__).parent.glob("*/[!_]*.py")
        if path.parent.name in {"cinema", "concerts", "festivals", "sports"}
    )
    assert list(sources.IMPORT_FAILURES) == ["concerts.broncos"]
    assert discovered == modules - 1

    outcomes = [
        SourceOutcome.failed("concerts.broncos", "import", SyntaxError("x")),
        SourceOutcome("venue", "fetch", "success", 1, "unknown"),
        *(
            SourceOutcome(name, "discover_occasions", "empty", 0, "complete")
            for name in CRITICAL_DISCOVERY
        ),
    ]
    events = {"movies_this_week": [], "big_events_radar": [object()]}
    assert publication_refusal({**events, "source_outcomes": outcomes}) is None


def test_a_module_that_fails_after_registering_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decorator registers while the module is still executing (#165 review).

    A module that raises after its class is registered must not leave that
    class behind, or the run would execute it and the gate would see a
    complete discovery from a module that failed to import.
    """
    failing = "boringhannover.sources.festivals.hannover_christmas"
    real_import = sources.importlib.import_module

    def import_module(name: str) -> object:
        module = real_import(name)  # registers HannoverChristmasCalendarSource
        if name == failing:
            raise RuntimeError("raised after registration")
        return module

    monkeypatch.setattr(sources.importlib, "import_module", import_module)
    sources.discover_sources()
    registry = sources.get_all_sources()
    assert "hannover_christmas_calendar" not in registry
    assert "hannover_festival_calendar" in registry
    assert list(sources.IMPORT_FAILURES) == ["festivals.hannover_christmas"]

    # Run what discovery left registered, with network-free stand-ins.
    monkeypatch.setattr(
        aggregator,
        "get_all_sources",
        lambda: (
            {"venue": Venue}
            | {name: Calendar for name in registry if name in CRITICAL_DISCOVERY}
        ),
    )
    result = fetch_all_events(now=NOW)
    assert publication_refusal(result) == (
        "missing critical occasion discovery: hannover_christmas_calendar "
        "(festivals.hannover_christmas import: failed, 0 usable, completion "
        "incomplete (RuntimeError: raised after registration))"
    )


def test_a_duplicate_source_name_raises_and_keeps_the_first() -> None:
    base.register_source("venue")(Venue)
    with pytest.raises(ValueError, match=r"'venue' is already registered by .*Venue"):
        base.register_source("venue")(Calendar)
    assert sources.get_all_sources()["venue"] is Venue


def test_a_duplicate_name_found_during_discovery_is_a_failed_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second module is reported; the run and the first source go on (#162)."""
    clashing = "boringhannover.sources.concerts.broncos"
    real_import = sources.importlib.import_module
    first = sources.get_all_sources()["faust_hannover"]

    def import_module(name: str) -> object:
        if name == clashing:
            base.register_source("faust_hannover")(Venue)
        return real_import(name)

    monkeypatch.setattr(sources.importlib, "import_module", import_module)
    sources.discover_sources()

    assert sources.get_all_sources()["faust_hannover"] is first
    monkeypatch.setattr(aggregator, "get_all_sources", lambda: {"venue": Venue})
    outcome = fetch_all_events(now=NOW)["source_outcomes"][0]
    assert (outcome.source, outcome.operation, outcome.state) == (
        "concerts.broncos",
        "import",
        "failed",
    )
    assert "already registered" in outcome.reason


def _with_occasion(cls: type[BaseSource], *, enabled: bool = True) -> type[BaseSource]:
    definition = OccasionDefinition(
        id="test:own",
        slug="own",
        name="Own Festival",
        kind="festival",
        start_date=NOW.date(),
        end_date=NOW.date(),
        location="Hannover",
        source_url="https://example.com/own",
        description="",
    )
    return type("Own", (cls,), {"occasion": definition, "enabled": enabled})


def test_a_source_s_own_occasion_comes_first_and_only_from_given_sources() -> None:
    own = _with_occasion(Venue)
    listed = replace(own.occasion, id="test:listed", slug="listed")

    class Listing(Calendar):
        def discover_occasions(self, *, now: datetime) -> list[OccasionDefinition]:
            return [listed]

    result = fetch_all_events(sources={"calendar": Listing, "own": own}, now=NOW)
    # First wins when both describe one occasion, whatever the source order.
    assert result["city_occasions"] == [own.occasion, listed]
    assert list(collect_occasion_definitions(result["city_occasions"])) == ["test:own"]

    off = _with_occasion(Venue, enabled=False)
    assert fetch_all_events(sources={"own": off}, now=NOW)["city_occasions"] == []
    with pytest.raises(ValueError, match="Duplicate City Occasion id: test:own"):
        fetch_all_events(sources={"own": own, "copy": own}, now=NOW)
