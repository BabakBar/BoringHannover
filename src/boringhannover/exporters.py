"""Exports: the web snapshot the frontend builds from, and the weekly archive."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from boringhannover.availability import listing_status
from boringhannover.constants import BERLIN_TZ, MAX_OCCASIONS
from boringhannover.deadlines import occasion_deadlines
from boringhannover.event_time import (
    FALLBACK_TIME,
    get_display_time,
    get_time_confidence,
    has_started,
)
from boringhannover.genre import normalize_genre
from boringhannover.languages import parse_language_label
from boringhannover.occasions import (
    OccasionBundle,
    OccasionDefinition,
    build_occasion_bundles,
    collect_occasion_definitions,
    occasion_area,
)
from boringhannover.radar_categories import classify_radar_category
from boringhannover.sanitize import (
    MAX_DESCRIPTION_LENGTH,
    MAX_TITLE_LENGTH,
    MAX_VENUE_LENGTH,
    sanitize_url,
    to_plain_text,
)
from boringhannover.snapshot import write_json_atomic


if TYPE_CHECKING:
    from collections.abc import Sequence

    from boringhannover.models import Event
    from boringhannover.source_outcomes import SourceOutcome

__all__ = [
    "archive_weekly_data",
    "display_date",
    "export_web_json",
    "format_web_event",
    "log_occasion_inventory",
    "movie_day",
    "occasion_programme_item",
]

logger = logging.getLogger(__name__)


def _format_duration(minutes: int) -> str:
    """Format duration in minutes to human-readable string."""
    if minutes <= 0:
        return ""
    hours, mins = divmod(minutes, 60)
    if hours > 0:
        return f"{hours}h{mins}m" if mins else f"{hours}h"
    return f"{mins}m"


_DAY_ABBREVS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
_GERMAN_DAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
_GERMAN_MONTHS = [
    "",
    "Jan",
    "Feb",
    "Mär",
    "Apr",
    "Mai",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Okt",
    "Nov",
    "Dez",
]


def display_date(day: date, year: int) -> str:
    """Return the German display date; a date outside ``year`` states its own."""
    text = f"{day.day} {_GERMAN_MONTHS[day.month]}"
    return f"{text} {day.year}" if day.year != year else text


def movie_day(day: date, movies: Sequence[object]) -> dict[str, object]:
    """One day group of the movie listing."""
    return {
        "day": _DAY_ABBREVS[day.weekday()],
        "date": day.strftime("%d.%m"),
        "movies": movies,
    }


def _attribution(event: Event) -> dict[str, str]:
    """Name the source that listed a row, so a later run can carry it."""
    source = event.metadata.get("source_id")
    return {"sourceId": str(source)} if source else {}


def format_web_event(
    event: Event,
    year: int,
    *,
    include_radar_facets: bool = True,
) -> dict[str, object]:
    """Format one event for regular and occasion web surfaces.

    ``year`` is the current calendar year in Berlin; a date outside it states
    its own. The ISO week-year only labels weeks: it differs around New Year.
    """
    dt = event.date
    day_name = _GERMAN_DAYS[dt.weekday()]

    event_type = event.metadata.get("event_type", "concert")
    raw_genre = event.metadata.get("genre")
    genre = normalize_genre(str(raw_genre)) if raw_genre else None
    subtitle = event.metadata.get("subtitle")
    status = listing_status(event.title, event.metadata.get("status"))
    programme_category = event.metadata.get("programme_category")
    end_time = event.metadata.get("end_time")
    image_url = event.metadata.get("image_url")
    source_name = event.metadata.get("source_name")

    formatted_event: dict[str, object] = {
        "title": to_plain_text(event.title, MAX_TITLE_LENGTH),
        "date": display_date(dt, year),
        "dateISO": dt.date().isoformat(),
        "day": day_name,
        "time": get_display_time(event),
        "timeConfidence": get_time_confidence(event),
        "endTime": to_plain_text(str(end_time), 5) if end_time else None,
        "venue": to_plain_text(event.venue, MAX_VENUE_LENGTH),
        "url": sanitize_url(event.url),
        "eventType": to_plain_text(str(event_type), 50) if event_type else "concert",
        "genre": to_plain_text(str(genre), 50) if genre else None,
        "programmeCategory": (
            to_plain_text(str(programme_category), 50) if programme_category else None
        ),
        "description": (
            to_plain_text(str(subtitle), MAX_DESCRIPTION_LENGTH) if subtitle else None
        ),
        "imageUrl": sanitize_url(str(image_url)) if image_url else None,
        "status": status,
    }
    if include_radar_facets:
        formatted_event["radarCategory"] = classify_radar_category(
            event.title,
            description=str(subtitle or ""),
            event_type=str(event_type or ""),
            type_assumed=bool(event.metadata.get("event_type_assumed"))
            or "event_type" not in event.metadata,
            genre=str(genre or ""),
        )
        formatted_event |= _attribution(event)
        if source_name:
            formatted_event["sourceName"] = to_plain_text(
                str(source_name),
                MAX_VENUE_LENGTH,
            )
    return formatted_event


def occasion_programme_item(event: Event, year: int) -> dict[str, object]:
    """Format a programme item; occasion pages publish no third-party photos."""
    item = format_web_event(event, year, include_radar_facets=False)
    del item["imageUrl"]
    return item


def _occasion_description(definition: OccasionDefinition) -> str:
    """Return own English copy, or a factual fallback from name and place.

    A source teaser is third-party, usually German prose and is never
    published; the fallback states nothing the source did not.
    """
    if definition.description:
        return to_plain_text(definition.description, 240)
    name = to_plain_text(definition.name, MAX_TITLE_LENGTH)
    place = to_plain_text(definition.location, MAX_VENUE_LENGTH)
    subject = f"{name} at {place}" if place else name
    if not subject.endswith((".", "!", "?", "…")):
        subject += "."
    return f"{subject} See the source for details."


def _occasion_summary(
    bundle: OccasionBundle,
    programme: list[dict[str, object]],
    *,
    generated_at: datetime,
) -> dict[str, object]:
    """Create the small City Occasion record consumed by the homepage."""
    definition = bundle.definition
    upcoming = [
        item
        for event, item in zip(bundle.events, programme, strict=True)
        if not has_started(
            event.date,
            generated_at,
            fallback_time=get_time_confidence(event) == FALLBACK_TIME,
        )
    ]
    preview = upcoming[:3] if upcoming else programme[:3]
    locations = {event.venue for event in bundle.events if event.venue}

    summary: dict[str, object] = {
        "id": definition.id,
        "slug": definition.slug,
        **({"formerSlug": definition.former_slug} if definition.former_slug else {}),
        "name": to_plain_text(definition.name, MAX_TITLE_LENGTH),
        "kind": to_plain_text(definition.kind, 50),
        "startDate": definition.start_date.isoformat(),
        "endDate": definition.end_date.isoformat(),
        "location": to_plain_text(definition.location, MAX_VENUE_LENGTH),
        "description": _occasion_description(definition),
        "sourceUrl": sanitize_url(definition.source_url),
        "status": bundle.status,
        "programmeCount": len(programme),
        "locationCount": len(locations),
        "programmePath": f"occasions/{definition.slug}.json",
        "preview": preview,
    }
    # Optional schedule evidence. Keys are omitted when unknown so older
    # snapshots keep their shape. Active occurrences stop at the discovery
    # horizon; retained pages keep historical dates and the true overall end.
    occurrences = (
        definition.occurrences
        if bundle.status == "ended"
        else definition.occurrences_within(generated_at.astimezone(BERLIN_TZ).date())
    )
    if occurrences:
        summary["occurrences"] = [
            {
                "date": occurrence.date.isoformat(),
                **(
                    {"startTime": occurrence.start_time}
                    if occurrence.start_time
                    else {}
                ),
                **({"endTime": occurrence.end_time} if occurrence.end_time else {}),
            }
            for occurrence in occurrences
        ]
    if definition.schedule_confidence:
        summary["scheduleConfidence"] = definition.schedule_confidence
    if definition.schedule_confidence == "unknown" and definition.hours_text:
        # Never cut off a schedule's conditions or exclusions. Oversized source
        # wording stays behind the source link instead of publishing a fragment.
        hours_text = to_plain_text(definition.hours_text, len(definition.hours_text))
        if len(hours_text) <= 4000:
            summary["hoursText"] = hours_text
    if definition.source_status:
        summary["sourceStatus"] = definition.source_status
    if definition.previous_start_date:
        summary["previousStartDate"] = definition.previous_start_date.isoformat()
    # Detail-sheet facts, only when the source states them.
    if definition.place:
        place = definition.place
        summary["place"] = {
            **(
                {"venue": to_plain_text(place.venue, MAX_VENUE_LENGTH)}
                if place.venue
                else {}
            ),
            "street": to_plain_text(place.street, MAX_VENUE_LENGTH),
            "postalCode": place.postal_code,
            "locality": to_plain_text(place.locality, MAX_VENUE_LENGTH),
        }
        if area := occasion_area(place):
            summary["area"], summary["place"]["municipality"] = area
    if definition.admission:
        summary["admission"] = [
            {
                **({"label": to_plain_text(item.label, 120)} if item.label else {}),
                "price": item.price,
                **({"isFrom": True} if item.is_from else {}),
            }
            for item in definition.admission
        ]
    summary["deadlines"] = occasion_deadlines(summary)
    return summary


def _export_occasions(
    bundles: list[OccasionBundle],
    output_path: Path,
    *,
    generated_at: datetime,
    year: int,
) -> list[dict[str, object]]:
    """Write per-occasion programmes and return homepage summaries."""
    occasions_path = output_path / "occasions"
    occasions_path.mkdir(parents=True, exist_ok=True)
    summaries: list[dict[str, object]] = []
    expected_files: set[str] = set()

    for bundle in bundles:
        programme = [occasion_programme_item(event, year) for event in bundle.events]
        summary = _occasion_summary(
            bundle,
            programme,
            generated_at=generated_at,
        )
        file_name = f"{bundle.definition.slug}.json"
        expected_files.add(file_name)
        write_json_atomic(
            occasions_path / file_name,
            {
                "meta": {
                    "updatedAt": generated_at.strftime("%a %d %b %H:%M"),
                },
                "occasion": summary,
                "programme": programme,
            },
        )
        summaries.append(summary)

    for stale_path in occasions_path.glob("*.json"):
        if stale_path.name not in expected_files:
            stale_path.unlink()
            logger.info("Removed expired occasion export %s", stale_path)

    return summaries


def export_web_json(
    movies: Sequence[Event],
    concerts: Sequence[Event],
    output_path: Path,
    week_num: int,
    year: int,
    *,
    occasion_definitions: Sequence[OccasionDefinition] = (),
    generated_at: datetime | None = None,
) -> None:
    """Export JSON specifically formatted for the web frontend.

    Creates a structure optimized for the boringhannover frontend:
    - Movies grouped by date with display-ready formatting
    - Concerts with German date formatting
    - All text pre-formatted for display

    Args:
        movies: List of movie events.
        concerts: List of concert events.
        output_path: Path to output directory.
        week_num: Current ISO week number.
        year: The ISO week's year, which labels the week.
        generated_at: The run's clock; its Berlin year decides which dates
            state their year.
    """
    generated_at = generated_at or datetime.now(BERLIN_TZ)
    calendar_year = generated_at.astimezone(BERLIN_TZ).year
    json_path = output_path / "web_events.json"

    # Group movies by date
    movies_by_date: dict[str, list[dict[str, str | int | list[str] | None]]] = {}
    for event in movies:
        date_key = event.date.strftime("%Y-%m-%d")
        if date_key not in movies_by_date:
            movies_by_date[date_key] = []

        language, subtitles = parse_language_label(
            str(event.metadata.get("language") or "")
        )
        rating = event.metadata.get("rating")

        # Get primary genre (first one if available)
        genres = event.metadata.get("genres", [])
        primary_genre = genres[0] if isinstance(genres, list) and genres else None

        movies_by_date[date_key].append(
            {
                "title": to_plain_text(event.title, MAX_TITLE_LENGTH),
                "year": event.metadata.get("year"),
                "time": event.date.strftime("%H:%M"),
                "venue": to_plain_text(event.venue, MAX_VENUE_LENGTH),
                "duration": _format_duration(
                    int(dur)
                    if isinstance(dur := event.metadata.get("duration", 0), int)
                    else 0
                ),
                "language": language,
                "subtitles": subtitles,
                # FSK 0 is a rating; only an absent one is unknown.
                "rating": f"FSK{rating}" if rating is not None else None,
                "genre": to_plain_text(primary_genre, 50) if primary_genre else None,
                "url": sanitize_url(event.url),
                **_attribution(event),
            }
        )

    # Convert to frontend format (sorted by date)
    movies_list = []
    for date_key in sorted(movies_by_date.keys()):
        dt = datetime.fromisoformat(date_key)
        date_movies: list[dict[str, str | int | list[str] | None]] = movies_by_date[
            date_key
        ]
        sorted_movies = sorted(
            date_movies,
            key=lambda m: str(m.get("time", "")) if isinstance(m, dict) else "",
        )
        movies_list.append(movie_day(dt, sorted_movies))

    regular_concerts, occasion_bundles = build_occasion_bundles(
        concerts,
        occasion_definitions=occasion_definitions,
        now=generated_at,
    )
    concerts_list = [
        format_web_event(event, calendar_year)
        for event in sorted(regular_concerts, key=lambda event: event.date)
    ]
    occasions = _export_occasions(
        occasion_bundles,
        output_path,
        generated_at=generated_at,
        year=calendar_year,
    )

    # Build final structure
    data = {
        "meta": {
            "week": week_num,
            "year": year,
            "updatedAt": generated_at.strftime("%a %d %b %H:%M"),
            # Export time for the frontend's freshness checks, not evidence of
            # a significant content change to every page in the snapshot.
            "updatedAtISO": generated_at.isoformat(),
        },
        "movies": movies_list,
        "concerts": concerts_list,
        "occasions": occasions,
    }

    write_json_atomic(json_path, data)

    logger.info("Exported web frontend JSON to %s (atomic write)", json_path)
    log_occasion_inventory(len(occasions), "exported")


def log_occasion_inventory(count: int, stage: str) -> None:
    """Report the occasion count against the limit, early enough to act on it.

    Beyond the limit every publication is refused, so the site would go stale
    in the busiest season. Each run logs its fresh export, and a production
    run also logs the total once known occasions are carried forward.
    """
    level = logging.WARNING if count >= 0.8 * MAX_OCCASIONS else logging.INFO
    logger.log(
        level,
        "Occasion inventory (%s): %d of at most %d",
        stage,
        count,
        MAX_OCCASIONS,
    )


def archive_weekly_data(
    movies: Sequence[Event],
    concerts: Sequence[Event],
    output_path: Path,
    week_num: int,
    year: int,
    *,
    occasion_definitions: Sequence[OccasionDefinition] = (),
    source_outcomes: Sequence[SourceOutcome] = (),
    now: datetime | None = None,
) -> None:
    """Archive everything this run captured, without the website's trimming.

    Each concert records its occasion: the one that claimed it in the web
    export (by explicit id, or by name and date), else any explicit id the
    source set. Occasion definitions are kept whole, including occasions
    without a programme. Each source operation's outcome keeps its counts.
    """
    current = now or datetime.now(BERLIN_TZ)
    _, bundles = build_occasion_bundles(
        concerts, occasion_definitions=occasion_definitions, now=current
    )
    # What bundling saw, including sources' own definitions, plus discovered
    # duplicates it set aside: nothing a concert can point at is lost.
    known = collect_occasion_definitions(occasion_definitions)
    archived_definitions = [
        *known.values(),
        *(d for d in occasion_definitions if d.id not in known),
    ]
    claimed = {
        id(event): bundle.definition.id for bundle in bundles for event in bundle.events
    }

    def record(event: Event) -> dict[str, object]:
        return {
            "title": event.title,
            "date": event.date.isoformat(),
            "venue": event.venue,
            "url": event.url,
            "metadata": dict(event.metadata),
        }

    data = {
        "meta": {
            "week": week_num,
            "year": year,
            "archived_at": current.isoformat(),
        },
        "movies": [record(event) for event in movies],
        "concerts": [
            {
                **record(event),
                "occasion_id": claimed.get(id(event))
                or event.metadata.get("occasion_id")
                or None,
            }
            for event in concerts
        ],
        "occasions": [asdict(definition) for definition in archived_definitions],
        "source_outcomes": [asdict(outcome) for outcome in source_outcomes],
    }

    archive_dir = output_path / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"{year}-W{week_num:02d}.json"
    archive_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, default=_isoformat),
        encoding="utf-8",
    )

    logger.info("Archived weekly data to %s", archive_path)


def _isoformat(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    msg = f"Cannot archive {type(value).__name__}"
    raise TypeError(msg)
