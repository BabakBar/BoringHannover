"""Reconcile a fresh export with the published snapshot, keeping known occasions."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from boringhannover.availability import CHANGE_STATUSES, act_title
from boringhannover.constants import (
    BERLIN_TZ,
    MAX_OCCASIONS,
    OCCASION_LOOKAHEAD_DAYS,
)
from boringhannover.deadlines import expires_at, occasion_deadlines
from boringhannover.exporters import (
    format_web_event,
    log_occasion_inventory,
    occasion_programme_item,
)
from boringhannover.occasions import (
    OccasionDefinition,
    collect_occasion_definitions,
    names_occasion,
    occasion_status_on,
)
from boringhannover.sanitize import to_plain_text
from boringhannover.snapshot import (
    MAX_FILE_BYTES,
    MAX_PUBLICATION_BYTES,
    Record,
    as_date,
    as_object,
    as_rows,
    text_field,
    validate_events,
    validate_programmes,
    validate_summary,
    write_json_atomic,
)


if TYPE_CHECKING:
    from boringhannover.models import Event


__all__ = ["reconcile_occasions"]

logger = logging.getLogger(__name__)


def _refresh(programme: Record, today: date, now: datetime) -> None:
    summary = as_object(programme["occasion"])
    start, end = as_date(summary["startDate"]), as_date(summary["endDate"])
    summary["status"] = occasion_status_on(start, end, today)
    if "occurrences" in summary and today <= end:
        summary["occurrences"] = [
            item
            for item in as_rows(summary["occurrences"])
            if today
            <= as_date(item["date"])
            <= today + timedelta(days=OCCASION_LOOKAHEAD_DAYS)
        ]
    items = validate_events(programme["programme"])
    upcoming = [
        item
        for item in items
        if item.get("dateISO") is not None
        and (
            as_date(item["dateISO"]) > today
            or (
                as_date(item["dateISO"]) == today
                and (
                    not item.get("time")
                    or text_field(item, "time") >= now.strftime("%H:%M")
                )
            )
        )
    ]
    summary["programmeCount"] = len(items)
    summary["locationCount"] = len(
        {text_field(item, "venue") for item in items if item["venue"]}
    )
    summary["preview"] = (upcoming or items)[:3]
    summary.pop("imageUrl", None)
    # Also gives a record published before the field existed its deadlines.
    summary["deadlines"] = occasion_deadlines(summary)
    for item in [*items, *validate_events(summary["preview"])]:
        item.pop("imageUrl", None)


def _refines_unknown_schedule(previous: Record, definition: OccasionDefinition) -> bool:
    """An unchanged source schedule may acquire narrower confirmed dates."""
    if (
        previous.get("scheduleConfidence") != "unknown"
        or definition.schedule_confidence not in ("continuous", "discrete")
        or not definition.hours_text
    ):
        return False
    return (
        previous.get("hoursText")
        == to_plain_text(definition.hours_text, len(definition.hours_text))
        and as_date(previous["startDate"]) <= definition.start_date
        and definition.end_date <= as_date(previous["endDate"])
    )


def _retains_sparse_appointments(previous: Record, fresh: Record, today: date) -> bool:
    if (
        previous.get("scheduleConfidence") != "discrete"
        or fresh.get("scheduleConfidence") != "discrete"
    ):
        return False
    old_dates = {
        text_field(item, "date")
        for item in as_rows(previous.get("occurrences", []))
        if as_date(item["date"]) >= today
    }
    return bool(
        old_dates
        & {text_field(item, "date") for item in as_rows(fresh.get("occurrences", []))}
    )


def _only_drops_past_dates(previous: Record, fresh: Record, today: date) -> bool:
    """Every confirmed date still ahead stands, so the same run continues.

    A delayed opening differs: it removes dates that are still ahead.
    """
    ahead = {
        text_field(item, "date")
        for item in as_rows(previous.get("occurrences", []))
        if as_date(item["date"]) >= today
    }
    return bool(ahead) and ahead <= {
        text_field(item, "date") for item in as_rows(fresh.get("occurrences", []))
    }


def _event_key(item: Record) -> tuple[str, ...]:
    return tuple(
        text_field(item, key) if item.get(key) is not None else ""
        for key in ("title", "dateISO", "time", "venue", "url")
    )


def _same_act(prior: Record, fresh: Record) -> bool:
    """Whether two rows describe the same performance, allowing a status edit.

    Venues announce a change by editing the row in place: ZAG Arena renamed
    "KONSTANTINOS ARGIROS" to "KONSTANTINOS ARGIROS - ABGESAGT", and a
    cancelled LUX card drops its start time. A shared listing URL alone is no
    evidence (a source may fall back to its programme URL for every act), so
    the titles must also agree once status notices are removed. Times must
    agree when both rows state one.
    """
    if not prior.get("url") or any(
        prior.get(key) != fresh.get(key) for key in ("url", "dateISO", "venue")
    ):
        return False
    act = act_title(text_field(prior, "title"))
    if not act or act != act_title(text_field(fresh, "title")):
        return False
    time, other = fresh.get("time"), prior.get("time")
    return not time or not other or time == other


def _edited_performance(
    items: list[Record],
    fresh: Record,
    fresh_rows: Sequence[Record],
    fresh_keys: set[tuple[str, ...]],
) -> Record | None:
    """Return the one prior item this fresh row edits, or None.

    Exact matches are settled first: a prior item some fresh row matches
    exactly, or a fresh row added earlier in this run, is never a candidate.
    The match must then be unique on both sides, so two performances of the
    same act with unknown times are left side by side.
    """
    candidates = [
        item
        for item in items
        if _event_key(item) not in fresh_keys and _same_act(item, fresh)
    ]
    if len(candidates) != 1:
        return None
    (prior,) = candidates
    prior_keys = {_event_key(item) for item in items}
    key = _event_key(fresh)
    rivals = [
        row
        for row in fresh_rows
        if (row_key := _event_key(row)) != key
        and row_key not in prior_keys
        and _same_act(prior, row)
    ]
    return None if rivals else prior


def _partition_carried_programmes(
    manifest: Record,
    programmes: dict[str, Record],
    carried: set[str],
    events: Sequence[Event],
    now: datetime,
) -> None:
    radar = validate_events(manifest["concerts"])
    # Rows are compared with the export's, so they need its display year.
    year = now.astimezone(BERLIN_TZ).year
    fresh_rows = [occasion_programme_item(event, year) for event in events]
    fresh_keys = {_event_key(row) for row in fresh_rows}
    for event in events:
        row = format_web_event(event, year)
        if row not in radar:
            continue
        explicit_id = event.metadata.get("occasion_id")
        explicit_id = explicit_id.strip() if isinstance(explicit_id, str) else ""
        matches = []
        for identity in carried:
            summary = as_object(programmes[identity]["occasion"])
            if (
                not as_date(summary["startDate"])
                <= event.date.date()
                <= as_date(summary["endDate"])
            ):
                continue
            place = as_object(summary.get("place") or {})
            if explicit_id == identity or (
                not explicit_id
                and names_occasion(
                    event,
                    text_field(summary, "name"),
                    [
                        str(summary.get("location") or ""),
                        str(place.get("venue") or ""),
                    ],
                )
            ):
                matches.append(identity)
        if len(matches) != 1:
            continue
        programme = programmes[matches[0]]
        items = validate_events(programme["programme"])
        fresh = occasion_programme_item(event, year)
        key = _event_key(fresh)
        prior = next((item for item in items if _event_key(item) == key), None)
        if prior is None:
            prior = _edited_performance(items, fresh, fresh_rows, fresh_keys)
        # A change once observed stays until the venue states another one: a
        # vanished marker is no proof of reinstatement (#26), but a newer
        # cancellation replaces an older postponement.
        if (
            prior is not None
            and "status" not in event.metadata
            and fresh.get("status") not in CHANGE_STATUSES
            and prior.get("status") in CHANGE_STATUSES
        ):
            fresh["status"] = prior["status"]
        programme["programme"] = [
            item for item in items if item is not prior and _event_key(item) != key
        ] + [fresh]
        radar.remove(row)
    manifest["concerts"] = radar
    for identity in carried:
        programme = programmes[identity]
        items = validate_events(programme["programme"])
        items.sort(
            key=lambda item: (
                text_field(item, "dateISO")
                if item.get("dateISO") is not None
                else "9999-12-31",
                text_field(item, "time") if item.get("time") else "",
                text_field(item, "title"),
            )
        )
        programme["programme"] = items
        _refresh(programme, now.date(), now)


def reconcile_occasions(
    output_dir: str | Path,
    prior: dict[str, Record],
    *,
    definitions: Sequence[OccasionDefinition],
    now: datetime,
    events: Sequence[Event] = (),
) -> list[str]:
    """Merge validated prior web records without reconstructing lost source metadata.

    Returns the identities kept at their published record after a per-occasion conflict.
    """
    root = Path(output_dir)
    manifest = as_object(json.loads((root / "web_events.json").read_bytes()))
    current = validate_programmes(
        manifest, lambda path: as_object(json.loads((root / path).read_bytes()))
    )
    current_definitions = collect_occasion_definitions(definitions)
    today = now.astimezone(BERLIN_TZ).date()
    carried: set[str] = set()
    quarantined: list[str] = []
    for identity, old in prior.items():
        previous = as_object(old["occasion"])
        for other_id, other in list(current.items()):
            if identity == other_id:
                continue
            candidate = as_object(other["occasion"])
            if candidate["sourceUrl"] == previous["sourceUrl"]:
                raise ValueError("Current and prior occasion identities conflict")
            if candidate["slug"] == previous["slug"]:
                # The published page keeps its URL; only the newcomer waits.
                logger.error(
                    "Quarantined occasion %s: its slug %r is published by %s",
                    other_id,
                    candidate["slug"],
                    identity,
                )
                quarantined.append(other_id)
                current.pop(other_id)
        definition = current_definitions.get(identity)
        if definition is not None and (
            previous["slug"] not in (definition.slug, definition.former_slug)
            or definition.source_url != previous["sourceUrl"]
        ):
            # One occasion's identity change must not hold back the whole site:
            # it keeps its published record and the run still fails after sync.
            logger.error(
                "Quarantined occasion %s: slug or source identity changed; "
                "keeping its published record",
                identity,
            )
            quarantined.append(identity)
            current.pop(identity, None)
            definition = None
        if definition is not None:
            if identity not in current:
                continue
            fresh = as_object(current[identity]["occasion"])
            retained_evidence = False
            old_start, new_start = (
                as_date(previous["startDate"]),
                as_date(fresh["startDate"]),
            )
            # A later start the source states itself is current evidence: keep the
            # published start only where the listing merely drops past dates.
            if (
                new_start > old_start
                and fresh.get("sourceStatus") != "rescheduled"
                and not _refines_unknown_schedule(previous, definition)
                and (
                    (new_start == today and fresh["endDate"] == previous["endDate"])
                    or _only_drops_past_dates(previous, fresh, today)
                    or _retains_sparse_appointments(previous, fresh, today)
                )
            ):
                fresh["startDate"] = previous["startDate"]
                if previous.get("scheduleConfidence") == "discrete":
                    # The days left may be gapless; the whole run was not.
                    fresh["scheduleConfidence"] = "discrete"
                retained_evidence = True
            if "sourceStatus" not in fresh and "sourceStatus" in previous:
                fresh["sourceStatus"] = previous["sourceStatus"]
                retained_evidence = True
            if (
                fresh.get("sourceStatus") == "rescheduled"
                and "previousStartDate" not in fresh
            ):
                fresh["previousStartDate"] = previous.get(
                    "previousStartDate", previous["startDate"]
                )
                retained_evidence = True
            if retained_evidence:
                current[identity]["meta"] = deepcopy(old["meta"])
            if today > as_date(fresh["endDate"]) and not current[identity]["programme"]:
                # An empty fresh fetch does not erase the retained programme.
                current[identity]["programme"] = [
                    deepcopy(item)
                    for item in validate_events(old["programme"])
                    if item.get("dateISO") is not None
                    and as_date(fresh["startDate"])
                    <= as_date(item["dateISO"])
                    <= as_date(fresh["endDate"])
                ]
            _refresh(current[identity], today, now.astimezone(BERLIN_TZ))
            continue
        if identity in current:
            raise ValueError("Current occasion has no matching source definition")
        start, end = as_date(previous["startDate"]), as_date(previous["endDate"])
        if now >= expires_at(end) or start > today + timedelta(
            days=OCCASION_LOOKAHEAD_DAYS
        ):
            continue
        if (
            today <= end
            and previous.get("scheduleConfidence") == "discrete"
            and not any(
                today
                <= as_date(item["date"])
                <= today + timedelta(days=OCCASION_LOOKAHEAD_DAYS)
                for item in as_rows(previous.get("occurrences", []))
            )
        ):
            continue
        current[identity] = deepcopy(old)
        _refresh(current[identity], today, now.astimezone(BERLIN_TZ))
        carried.add(identity)
    log_occasion_inventory(len(current), "with carried-forward occasions")
    if len(current) > MAX_OCCASIONS:
        raise ValueError("Reconciled occasion inventory exceeds read budget")
    _partition_carried_programmes(
        manifest, current, carried, events, now.astimezone(BERLIN_TZ)
    )
    summaries = []
    for programme in current.values():
        summary = as_object(programme["occasion"])
        validate_summary(summary)
        summaries.append(summary)
    summaries.sort(
        key=lambda item: (text_field(item, "startDate"), text_field(item, "name"))
    )
    # Validate the whole reconciliation before replacing any candidate file.
    manifest["occasions"] = summaries
    sizes = [
        len(json.dumps(value, indent=2, ensure_ascii=False).encode())
        for value in [manifest, *current.values()]
    ]
    if max(sizes) > MAX_FILE_BYTES or sum(sizes) > MAX_PUBLICATION_BYTES:
        raise ValueError("Reconciled publication exceeds read budget")
    for programme in current.values():
        path = text_field(as_object(programme["occasion"]), "programmePath")
        write_json_atomic(root / path, programme)
    write_json_atomic(root / "web_events.json", manifest)
    logger.info(
        "Carried forward %d known occasions; original fact timestamps retained",
        len(carried),
    )
    return quarantined
