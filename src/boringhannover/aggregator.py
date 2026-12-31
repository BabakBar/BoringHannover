"""Event aggregation from all registered sources.

This module provides the central orchestration for fetching events
from all registered sources and categorizing them for output.

Usage:
    from boringhannover.aggregator import fetch_all_events

    events = fetch_all_events()
    # Returns: {"movies_this_week": [...], "big_events_radar": [...], ...}
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime
from typing import TYPE_CHECKING

from boringhannover.constants import BERLIN_TZ, EVENT_LOOKAHEAD_DAYS
from boringhannover.occasions import same_place, shares_act
from boringhannover.source_outcomes import IncompleteDiscoveryError, SourceOutcome
from boringhannover.sources import (
    declared_sources,
    get_all_sources,
    get_import_failures,
)
from boringhannover.sources.base import BaseSource


if TYPE_CHECKING:
    from collections.abc import Mapping

    from boringhannover.models import Event
    from boringhannover.occasions import OccasionDefinition
    from boringhannover.output import EventsData

__all__ = ["fetch_all_events"]

logger = logging.getLogger(__name__)


def fetch_all_events(
    sources: Mapping[str, type[BaseSource]] | None = None,
    *,
    now: datetime | None = None,
) -> EventsData:
    """Fetch and categorize events from all registered sources.

    Orchestrates all registered and enabled scrapers, then categorizes
    events into time-based buckets:
    - movies_this_week: Movie showtimes within the configured lookahead window
    - big_events_radar: Concerts/events within the configured lookahead window

    Both categories use the same 2-week window to keep the UI focused.

    Fetching and occasion discovery are separate operations: each records a
    SourceOutcome, and one failing does not skip the other. A source that
    only carries its own occasion definition discovers nothing, so it records
    no discovery outcome. A disabled source records nothing, except that a
    disabled discovering source records a "disabled" discovery outcome so the
    publication gate can tell it from a missing one. Reading the registry also
    reports each source module that failed to import, and a failed fetch for
    each source it declares, so their published listings are carried forward.
    Every event names its source in ``metadata["source_id"]``.

    Args:
        sources: Sources to fetch from; defaults to every registered source.
        now: The clock every source and both windows share; defaults to now.

    Returns:
        Categorized event lists, every occasion read (including those from a
        partial discovery) and each operation's outcome.

    Example:
        >>> events = fetch_all_events()
        >>> print(f"Movies: {len(events['movies_this_week'])}")
        >>> print(f"Radar: {len(events['big_events_radar'])}")
    """
    now = now or datetime.now(BERLIN_TZ)
    logger.info("Fetching events from all registered sources...")

    all_movies: list[Event] = []
    radar_events: list[Event] = []
    outcomes: list[SourceOutcome] = []

    if sources is None:
        sources = get_all_sources()
        for module, exc in sorted(get_import_failures().items()):
            outcomes.append(SourceOutcome.failed(module, "import", exc))
            outcomes.extend(
                SourceOutcome.failed(name, "fetch", exc)
                for name in declared_sources(module)
                if name not in sources
            )
    logger.info("Found %d registered sources", len(sources))
    # First, so a source's own definition outranks a calendar's listing of it.
    city_occasions = _own_occasions(sources)

    # Fetch from each enabled source with rate limiting
    for name, source_cls in sources.items():
        try:
            source = source_cls()
        except Exception as exc:
            logger.warning("Source %s failed: %s", name, exc)
            outcomes.append(SourceOutcome.failed(name, "fetch", exc))
            if _discovers_occasions(source_cls):
                outcomes.append(SourceOutcome.failed(name, "discover_occasions", exc))
            continue

        # Skip disabled sources
        if not source.enabled:
            logger.debug("Skipping disabled source: %s", name)
            if _discovers_occasions(source_cls):
                logger.warning("Occasion discovery for source %s is disabled", name)
                outcomes.append(SourceOutcome.disabled(name, "discover_occasions"))
            continue

        events, outcome = _fetch(name, source, now)
        outcomes.append(outcome)
        # Categorize events by type
        for event in events:
            event.metadata["source_id"] = name
            if event.category == "movie":
                all_movies.append(event)
            else:
                radar_events.append(event)

        occasions, outcome = _discover_occasions(name, source, now)
        city_occasions.extend(occasions)
        if outcome is not None:
            outcomes.append(outcome)

    states = Counter(outcome.state for outcome in outcomes)
    logger.info(
        "Source outcomes: %s",
        ", ".join(f"{count} {state}" for state, count in sorted(states.items()))
        or "none",
    )

    # Filter movies to the configured lookahead window
    movies_this_week = sorted(
        (m for m in all_movies if m.is_within_next_days(EVENT_LOOKAHEAD_DAYS, now=now)),
        key=lambda e: e.date,
    )

    radar_events = _without_repeats(
        radar_events,
        {name for name, source_cls in sources.items() if source_cls.lists_other_venues},
    )
    # Filter concerts to the same lookahead window as movies
    big_events_radar = sorted(
        (
            r
            for r in radar_events
            if r.is_within_next_days(EVENT_LOOKAHEAD_DAYS, now=now)
        ),
        key=lambda e: e.date,
    )

    logger.info(
        "Aggregation complete: %d movies, %d concerts (next %d days)",
        len(movies_this_week),
        len(big_events_radar),
        EVENT_LOOKAHEAD_DAYS,
    )

    return {
        "movies_this_week": movies_this_week,
        "big_events_radar": big_events_radar,
        "city_occasions": city_occasions,
        "source_outcomes": outcomes,
    }


def _without_repeats(events: list[Event], secondary: set[str]) -> list[Event]:
    """Drop a secondary source's row when the venue lists the same act that day.

    The venue's own row has the start time and links to its page. A gig the
    venue does not list stays: for some, the secondary source is the only one.
    """
    own = [event for event in events if event.metadata["source_id"] not in secondary]
    return [
        event
        for event in events
        if event.metadata["source_id"] not in secondary
        or not any(
            event.date.date() == other.date.date()
            and same_place(event.venue, other.venue)
            and shares_act(event.title, other.title)
            for other in own
        )
    ]


def _fetch(
    name: str, source: BaseSource, now: datetime
) -> tuple[list[Event], SourceOutcome]:
    """Fetch one source's events; a failure isolates to this source.

    No fetch adapter confirms it read its whole source, so completion stays
    unknown and an empty fetch is never proof that the source is empty. An
    adapter that counts its items is partial when too many were malformed or
    some were never seen.
    """
    logger.debug("Fetching from source: %s (%s)", name, source.source_name)
    try:
        events = source.fetch(now=now)
    except Exception as exc:
        logger.warning("Source %s failed: %s", name, exc)
        return [], SourceOutcome.failed(name, "fetch", exc)

    items = source.items
    shortfall = items.shortfall() if items is not None else ""
    if shortfall:
        logger.warning("Source %s is partial: %s", name, shortfall)
        return events, SourceOutcome.partial(
            name, "fetch", len(events), shortfall, items
        )
    logger.info(
        "Source %s: fetched %d events%s",
        source.source_name,
        len(events),
        f" ({items})" if items is not None else "",
    )
    return events, SourceOutcome.finished(
        name, "fetch", len(events), completion="unknown", items=items
    )


def _own_occasions(
    sources: Mapping[str, type[BaseSource]],
) -> list[OccasionDefinition]:
    """Return the definitions enabled sources carry themselves.

    They are configuration, so one survives its source failing to fetch.
    """
    own: dict[str, OccasionDefinition] = {}
    for source_cls in sources.values():
        if not source_cls.enabled:
            continue
        for definition in source_cls.occasions:
            if definition.id in own:
                msg = f"Duplicate City Occasion id: {definition.id}"
                raise ValueError(msg)
            own[definition.id] = definition
    return list(own.values())


def _discovers_occasions(source_cls: type[BaseSource]) -> bool:
    """Whether a source observes occasions rather than only carrying its own."""
    return source_cls.discover_occasions is not BaseSource.discover_occasions


def _discover_occasions(
    name: str,
    source: BaseSource,
    now: datetime,
) -> tuple[list[OccasionDefinition], SourceOutcome | None]:
    """Run one source's occasion discovery and record what it observed.

    The base implementation only returns the source's own definitions, which
    are configuration rather than an observation: _own_occasions has them
    already, and it records no outcome.
    A discovering source returns its complete inventory or raises; a partial
    one keeps every occasion it read.
    """
    if not _discovers_occasions(type(source)):
        return [], None

    try:
        occasions = source.discover_occasions(now=now)
    except IncompleteDiscoveryError as exc:
        logger.warning(
            "Occasion discovery for source %s is incomplete: %s", name, exc.reason
        )
        return exc.occasions, SourceOutcome.partial(
            name, "discover_occasions", len(exc.occasions), exc.reason
        )
    except Exception as exc:
        logger.warning("Occasion discovery for source %s failed: %s", name, exc)
        return [], SourceOutcome.failed(name, "discover_occasions", exc)

    return occasions, SourceOutcome.finished(
        name, "discover_occasions", len(occasions), completion="complete"
    )
