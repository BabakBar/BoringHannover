"""Keep a venue's published listings while a run cannot read it.

A source whose fetch failed, stopped short or came back empty has not shown
that its events are gone: no adapter confirms it read its whole source. Its
still-upcoming movie and Radar rows from the validated prior publication stay
published, next to whatever the run did read.

A carried row is kept only while it has not started and its date lies within
EVENT_LOOKAHEAD_DAYS. That was already true when the source was last read, and
the date never changes, so a row leaves at most that many days later, with the
first publication after its date.

Rows are attributed by ``sourceId``, the registered source name. A row without
one cannot be attributed and is not carried.
"""

from __future__ import annotations

import heapq
import json
import logging
import re
from datetime import date, datetime, timedelta
from itertools import chain, groupby
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING

from boringhannover.availability import act_title
from boringhannover.constants import BERLIN_TZ, EVENT_LOOKAHEAD_DAYS
from boringhannover.date_parsing import Clock, EventStart
from boringhannover.exporters import display_date, movie_day
from boringhannover.occasions import same_place
from boringhannover.snapshot import (
    MAX_FILE_BYTES,
    MAX_PUBLICATION_BYTES,
    Record,
    as_date,
    as_object,
    as_rows,
    decode_json,
    text_field,
    validate_events,
    write_json_atomic,
)


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator

    from boringhannover.source_outcomes import SourceOutcome, State


__all__ = ["carry_listings", "unread_sources"]

logger = logging.getLogger(__name__)

# One published row and its Berlin date, which a movie row does not carry itself.
Listing = tuple[date, Record]


def unread_sources(outcomes: Iterable[SourceOutcome]) -> dict[str, State]:
    """The sources whose fetch cannot vouch for their listings, with its state.

    A disabled or unregistered source records no fetch, so it is never here.
    """
    return {
        outcome.source: outcome.state
        for outcome in outcomes
        if outcome.operation == "fetch"
        and outcome.state in ("failed", "partial", "empty")
    }


def carry_listings(
    output_dir: str | Path,
    prior: Record,
    unread: Collection[str],
    *,
    now: datetime,
) -> frozenset[str]:
    """Add the unread sources' upcoming rows of ``prior`` to the candidate.

    ``prior`` is the published manifest and ``output_dir`` holds the reconciled
    candidate. A row the candidate already states, in its listings or in an
    occasion programme, is not added again. Returns the sources rows were
    carried for.
    """
    if not unread or not prior:
        return frozenset()
    root = Path(output_dir)
    manifest = decode_json((root / "web_events.json").read_bytes())
    programmes = [
        decode_json((root / text_field(summary, "programmePath")).read_bytes())
        for summary in as_rows(manifest["occasions"])
    ]
    now = now.astimezone(BERLIN_TZ)

    concerts = [(as_date(row.get("dateISO")), row) for row in _rows(manifest)]
    carried_concerts = _missing(
        (
            (as_date(row.get("dateISO")), row)
            for row in _rows(prior)
            if _source(row) in unread
        ),
        concerts,
        [
            (as_date(row["dateISO"]), row)
            for programme in programmes
            for row in as_rows(programme["programme"])
            if row.get("dateISO") is not None
        ],
        now,
    )
    movies = list(_movies(manifest))
    carried_movies = _missing(
        (item for item in _movies(prior) if _source(item[1]) in unread),
        movies,
        [],
        now,
    )
    carried = [*carried_concerts, *carried_movies]
    if not carried:
        return frozenset()

    validate_events([row for _, row in carried_concerts])
    # The display date states a year only outside the current one, so a row
    # published before New Year must not keep the year it needed then.
    carried_concerts = [
        (day, {**row, "date": display_date(day, now.year)})
        for day, row in carried_concerts
    ]
    # Both sides are in order already; merging keeps the fresh rows' order.
    manifest["concerts"] = [
        row
        for _, row in heapq.merge(
            concerts, carried_concerts, key=lambda item: _start(*item).at
        )
    ]
    merged = heapq.merge(
        movies,
        carried_movies,
        key=lambda item: (item[0], text_field(item[1], "time")),
    )
    manifest["movies"] = [
        movie_day(day, [row for _, row in group])
        for day, group in groupby(merged, key=itemgetter(0))
    ]

    sizes = [
        len(json.dumps(value, indent=2, ensure_ascii=False).encode())
        for value in [manifest, *programmes]
    ]
    if sizes[0] > MAX_FILE_BYTES or sum(sizes) > MAX_PUBLICATION_BYTES:
        raise ValueError("Publication with carried listings exceeds read budget")
    write_json_atomic(root / "web_events.json", manifest)

    sources = frozenset(str(_source(row)) for _, row in carried)
    logger.warning(
        "Carried forward %d published listings of unread sources: %s",
        len(carried),
        ", ".join(sorted(sources)),
    )
    return sources


def _source(row: Record) -> str | None:
    value = row.get("sourceId")
    return value if isinstance(value, str) else None


def _rows(manifest: Record) -> list[Record]:
    return as_rows(manifest.get("concerts", []))


def _movies(manifest: Record) -> Iterator[Listing]:
    """A manifest's movie rows with their dates.

    A day group names no year. The publication's own date supplies it, as the
    site does: a month before that one belongs to the next year.
    """
    updated = datetime.fromisoformat(
        text_field(as_object(manifest.get("meta")), "updatedAtISO")
    )
    for group in as_rows(manifest.get("movies", [])):
        day, month = map(int, text_field(group, "date").split("."))
        when = date(updated.year + (month < updated.month), month, day)
        for row in as_rows(group.get("movies")):
            yield when, row


def _start(day: date, row: Record) -> EventStart:
    """The row's start, as the run that read it saw it."""
    time = row.get("time")
    match = re.fullmatch(r"(\d{2}):(\d{2})", time) if isinstance(time, str) else None
    return EventStart(day, Clock.of(int(match[1]), int(match[2])) if match else None)


def _missing(
    prior: Iterable[Listing],
    fresh: list[Listing],
    programmed: list[Listing],
    now: datetime,
) -> list[Listing]:
    """The prior listings that are still upcoming and stated nowhere else."""
    today = now.date()
    last_day = today + timedelta(days=EVENT_LOOKAHEAD_DAYS)
    kept: list[Listing] = []
    for day, row in prior:
        if not today <= day <= last_day or _start(day, row).has_passed(now):
            continue
        # One source's own rows stay apart, as it published them.
        others = (item for item in kept if _source(item[1]) != _source(row))
        if not any(
            _same_listing((day, row), other)
            for other in chain(fresh, programmed, others)
        ):
            kept.append((day, row))
    return kept


def _same_listing(one: Listing, other: Listing) -> bool:
    """Whether two rows state one performance, whoever listed it.

    Sources spell venues differently and link to their own pages, so only the
    day, the act and the place count. Two stated times must agree.
    """
    (day, row), (other_day, other_row) = one, other
    time, other_time = row.get("time"), other_row.get("time")
    if day != other_day or (time and other_time and time != other_time):
        return False
    venue, other_venue = text_field(row, "venue"), text_field(other_row, "venue")
    return _act(row) == _act(other_row) and (
        venue == other_venue or same_place(venue, other_venue)
    )


def _act(row: Record) -> str:
    title = text_field(row, "title")
    return act_title(title) or title
