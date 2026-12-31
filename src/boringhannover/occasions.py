"""City Occasion identity, lifecycle, and programme classification.

Occasions are parent experiences such as Maschseefest. Their programme items
reuse the shared Event model but are kept out of the regular event timeline.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from boringhannover.constants import (
    BERLIN_TZ,
    OCCASION_LOOKAHEAD_DAYS,
)
from boringhannover.deadlines import ended_at, expires_at
from boringhannover.keywords import keyword_pattern


if TYPE_CHECKING:
    from collections.abc import Sequence

    from boringhannover.models import Event

__all__ = [
    "REGION_HANNOVER_MUNICIPALITIES",
    "Admission",
    "OccasionArea",
    "OccasionBundle",
    "OccasionDefinition",
    "OccasionStatus",
    "Occurrence",
    "Place",
    "ScheduleConfidence",
    "SourceStatus",
    "build_occasion_bundles",
    "classify_programme_item",
    "collect_occasion_definitions",
    "is_region_wide",
    "names_occasion",
    "occasion_area",
    "occasion_lifecycle",
    "occasion_status_on",
    "same_place",
    "shares_act",
]

logger = logging.getLogger(__name__)

OccasionStatus = Literal["upcoming", "happening_now", "final_weekend", "ended"]
# continuous: every date of the envelope is a confirmed date; discrete: only
# the listed dates are; unknown: the source schedule could not be parsed safely.
ScheduleConfidence = Literal["continuous", "discrete", "unknown"]
# Explicit source evidence only; a missing status means unknown, not scheduled.
SourceStatus = Literal["scheduled", "cancelled", "postponed", "rescheduled"]

OccasionArea = Literal["city", "region"]
# Region policy: an occasion in the city or in any municipality of Region
# Hannover is published, the latter as a day trip. One that spreads over the
# whole Region has no single place to go to, so discovery leaves it out.
#
# The 20 towns and municipalities of Region Hannover besides the city, as
# listed at https://www.hannover.de/Leben-in-der-Region-Hannover/
# Verwaltungen-Kommunen/Kommunen-in-der-Region-Hannover (read 2026-10-09).
# Only an exact official locality counts; villages and postcodes do not.
REGION_HANNOVER_MUNICIPALITIES: frozenset[str] = frozenset(
    {
        "Barsinghausen",
        "Burgdorf",
        "Burgwedel",
        "Garbsen",
        "Gehrden",
        "Hemmingen",
        "Isernhagen",
        "Laatzen",
        "Langenhagen",
        "Lehrte",
        "Neustadt am Rübenberge",
        "Pattensen",
        "Ronnenberg",
        "Seelze",
        "Sehnde",
        "Springe",
        "Uetze",
        "Wedemark",
        "Wennigsen",
        "Wunstorf",
    }
)
# hannover.de also abbreviates this one, on every page of Schloss Landestrost.
_LOCALITY_SPELLINGS: dict[str, str] = {"Neustadt a. Rbge.": "Neustadt am Rübenberge"}


@dataclass(frozen=True, slots=True)
class Occurrence:
    """One confirmed appointment; times are confirmed local HH:MM values."""

    date: date
    start_time: str | None = None
    end_time: str | None = None


@dataclass(frozen=True, slots=True)
class Place:
    """An official postal address; the venue name is optional."""

    street: str
    postal_code: str
    locality: str
    venue: str = ""


@dataclass(frozen=True, slots=True)
class Admission:
    """One official entry condition, keeping a stated minimum price qualified."""

    price: str
    label: str = ""
    is_from: bool = False


@dataclass(frozen=True, slots=True)
class OccasionDefinition:
    """Source-owned identity and lifecycle metadata for a City Occasion.

    ``description`` is own English copy; empty means the exporter publishes a
    factual fallback. ``source_summary`` is the source's teaser (usually
    German, third-party prose): evidence for parsing, never published.
    ``hours_text`` retains normalized schedule evidence after parsing as well;
    only unknown schedules expose that wording in the web snapshot.
    ``former_slug`` is the slug an earlier release published this occasion
    under; the site redirects it, and reconciliation accepts the rename.
    """

    id: str
    slug: str
    name: str
    kind: str
    start_date: date
    end_date: date
    location: str
    source_url: str
    description: str
    discovery_lead_days: int = OCCASION_LOOKAHEAD_DAYS
    source_summary: str = ""
    occurrences: tuple[Occurrence, ...] = ()
    schedule_confidence: ScheduleConfidence | None = None
    hours_text: str = ""
    source_status: SourceStatus | None = None
    previous_start_date: date | None = None
    place: Place | None = None
    admission: tuple[Admission, ...] = ()
    former_slug: str = ""

    def __post_init__(self) -> None:
        """Reject definitions that cannot produce stable public routes."""
        if not self.id or not self.slug or not self.name:
            msg = "Occasion id, slug, and name are required"
            raise ValueError(msg)
        if self.start_date > self.end_date:
            msg = f"Occasion {self.id!r} starts after it ends"
            raise ValueError(msg)
        if not self.source_url.startswith("https://"):
            msg = f"Occasion {self.id!r} requires an HTTPS source URL"
            raise ValueError(msg)
        if any(
            not self.start_date <= occurrence.date <= self.end_date
            for occurrence in self.occurrences
        ):
            msg = f"Occasion {self.id!r} has an occurrence outside its dates"
            raise ValueError(msg)

    def is_discoverable(self, today: date) -> bool:
        """Return whether this occasion belongs on active product surfaces.

        Sparse appointments are discoverable only while one falls inside the
        inclusive horizon; their envelope is not continuous availability.
        """
        if self.schedule_confidence == "discrete":
            return bool(self.occurrences_within(today))
        visible_from = self.start_date - timedelta(days=self.discovery_lead_days)
        return visible_from <= today <= self.end_date

    def occurrences_within(self, today: date) -> tuple[Occurrence, ...]:
        """Return confirmed appointments from today through the horizon.

        The shared OCCASION_LOOKAHEAD_DAYS bound applies even when a definition
        allows a longer discovery lead.
        """
        lead = min(self.discovery_lead_days, OCCASION_LOOKAHEAD_DAYS)
        horizon_end = today + timedelta(days=lead)
        return tuple(
            occurrence
            for occurrence in self.occurrences
            if today <= occurrence.date <= horizon_end
        )

    def status_on(self, today: date) -> OccasionStatus:
        """Return deterministic lifecycle copy for a published occasion.

        A final weekend is a Saturday or Sunday of a multi-day occasion that
        started before that weekend and ends within it.
        """
        return occasion_status_on(self.start_date, self.end_date, today)


def occasion_status_on(start: date, end: date, today: date) -> OccasionStatus:
    """Share date-derived lifecycle between source definitions and carried web records."""
    if today > end:
        return "ended"
    if today < start:
        return "upcoming"
    if today.weekday() >= 5:
        saturday = today - timedelta(days=today.weekday() - 5)
        if start < saturday and end <= saturday + timedelta(days=1):
            return "final_weekend"
    return "happening_now"


def occasion_area(place: Place) -> tuple[OccasionArea, str] | None:
    """Return the city or Region municipality of an official address.

    Unknown or unlisted localities stay unknown; they are not Hannover.
    """
    locality = _LOCALITY_SPELLINGS.get(place.locality, place.locality)
    if locality == "Hannover":
        return "city", "Hannover"
    if locality in REGION_HANNOVER_MUNICIPALITIES:
        return "region", locality
    return None


def is_region_wide(name: str, location: str) -> bool:
    """Whether a listing spans Region Hannover instead of naming one place."""
    text = f"{name} {location}".replace("\N{SOFT HYPHEN}", "").casefold()
    return "region hannover" in text


def occasion_lifecycle(
    definition: OccasionDefinition,
    now: datetime,
) -> OccasionStatus | None:
    """Return the publishable lifecycle, including seven post-end Berlin dates."""
    if ended_at(definition.end_date) <= now < expires_at(definition.end_date):
        return "ended"
    today = now.astimezone(BERLIN_TZ).date()
    if not definition.is_discoverable(today):
        return None
    return definition.status_on(today)


@dataclass(frozen=True, slots=True)
class OccasionBundle:
    """A discoverable occasion paired with its current programme items."""

    definition: OccasionDefinition
    status: OccasionStatus
    events: tuple[Event, ...]


# Whole words; ``*`` admits German compounds (see keyword_pattern).
_PROGRAMME_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Family",
        keyword_pattern(("famili*", "family", "kids", "kinder*")),
    ),
    (
        "Activities",
        keyword_pattern(
            ("*quiz*", "*workshop*", "yoga*", "sport", "*turnier*", "mitmach*")
        ),
    ),
    (
        "Shows",
        keyword_pattern(
            ("*comedy*", "poetry slam", "*show", "*shows", "*performance*", "*theater*")
        ),
    ),
    (
        "Party",
        keyword_pattern(
            (
                "after work",
                "afterwork*",
                "daydrinking",
                "*disco",
                "*party*",
                "tanzen",
            )
        ),
    ),
    (
        "Music",
        keyword_pattern(
            (
                "band",
                "bands",
                "bigband",
                "coverband",
                "liveband",
                "beats",
                "chor",
                "gospelchor",
                "kinderchor",
                "shantychor",
                "dj",
                "djs",
                "*festival*",
                "folk",
                "*konzert*",
                "live",
                "livemusik",
                "music",
                "*musik*",
                "*sänger*",
                "singer",
            )
        ),
    ),
    (
        "Food & Drink",
        keyword_pattern(
            (
                "bier*",
                "drink",
                "drinks",
                "*food",
                "happy hour",
                "kulinar*",
                "prosecco*",
                "wein*",
            )
        ),
    ),
)


def classify_programme_item(title: str, description: str = "") -> str | None:
    """Assign a conservative occasion-specific category from source-owned text."""
    searchable = f"{title} {description}".casefold()
    for category, pattern in _PROGRAMME_CATEGORY_RULES:
        if pattern.search(searchable):
            return category
    return None


def _identity_key(name: str) -> str:
    """Normalize an occasion name for cross-source discovery deduplication."""
    without_year = re.sub(r"\b20\d{2}\b", "", name.casefold())
    without_city = without_year.replace("hannover", "")
    return "".join(character for character in without_city if character.isalnum())


# Names many unrelated events share: alone they do not identify an occasion.
_GENERIC_OCCASION_WORDS: frozenset[str] = frozenset(
    {
        "adventsmarkt",
        "christkindlmarkt",
        "festival",
        "flohmarkt",
        "herbstfest",
        "herbstmarkt",
        "lichterfest",
        "nikolausmarkt",
        "oktoberfest",
        "sommerfest",
        "stadtfest",
        "weihnachtsmarkt",
        "winterfest",
        "wintermarkt",
    }
)


def _name_words(text: str) -> list[str]:
    """Split a name into comparable words, without accents, its year and the city."""
    plain = "".join(
        char
        for char in unicodedata.normalize("NFKD", text.replace("\N{SOFT HYPHEN}", ""))
        if not unicodedata.combining(char)
    )
    words = re.findall(r"\w+", plain.casefold())
    return [
        word
        for word in words
        if word != "hannover" and not re.fullmatch(r"20\d{2}", word)
    ]


def _contains_name(words: list[str], name: list[str]) -> bool:
    """Whether whole consecutive words spell the name, however it is spaced."""
    target = "".join(name)
    return bool(target) and any(
        "".join(words[start:end]) == target
        for start in range(len(words))
        for end in range(start + 1, len(words) + 1)
    )


def names_occasion(event: Event, name: str, locations: Sequence[str]) -> bool:
    """Whether an event's title names an occasion, so it joins its programme.

    The whole name must appear as whole words. A name made only of generic
    words, such as "Weihnachtsmarkt Hannover", is no evidence by itself: the
    event must then also take place at one of the occasion's locations.
    """
    wanted = _name_words(name)
    if len("".join(wanted)) < 7 or not _contains_name(_name_words(event.title), wanted):
        return False
    if not _GENERIC_OCCASION_WORDS.issuperset(wanted):
        return True
    return any(same_place(event.venue, location) for location in locations)


def same_place(one: str, other: str) -> bool:
    """Whether one venue name spells the other, such as "Capitol Hannover"."""
    left, right = _name_words(one), _name_words(other)
    return _contains_name(left, right) or _contains_name(right, left)


def shares_act(lineup: str, title: str) -> bool:
    """Whether a title names one of a line-up's acts ("Slope + Don't Try")."""
    words = _act_words(title)
    return any(
        _contains_name(words, _act_words(act)) for act in re.split(r"\s\+\s|,", lineup)
    )


def _act_words(text: str) -> list[str]:
    """Comparable words, however "and" is written."""
    return [word for word in _name_words(text) if word not in {"and", "und"}]


def _date_ranges_overlap(
    left: OccasionDefinition,
    right: OccasionDefinition,
) -> bool:
    return left.start_date <= right.end_date and right.start_date <= left.end_date


def collect_occasion_definitions(
    definitions: Sequence[OccasionDefinition],
) -> dict[str, OccasionDefinition]:
    """Merge one run's definitions by id, dropping duplicates and slug clashes.

    The first definition of an occasion wins; fetch_all_events puts its
    sources' own definitions ahead of the discovered ones. The slug names the
    public page and its file, so a second occasion with the same slug is left
    out rather than overwriting the first or failing the run.
    """
    merged: dict[str, OccasionDefinition] = {}
    for definition in definitions:
        if definition.id in merged:
            continue

        identity = _identity_key(definition.name)
        duplicate = next(
            (
                existing
                for existing in merged.values()
                if _identity_key(existing.name) == identity
                and _date_ranges_overlap(existing, definition)
            ),
            None,
        )
        if duplicate is not None:
            logger.info(
                "Occasion %r is already covered by %r",
                definition.name,
                duplicate.name,
            )
            continue

        clash = next((x for x in merged.values() if x.slug == definition.slug), None)
        if clash is not None:
            logger.error(
                "Left out occasion %s: its slug %r already belongs to %s",
                definition.id,
                definition.slug,
                clash.id,
            )
            continue
        merged[definition.id] = definition

    return merged


def build_occasion_bundles(
    events: Sequence[Event],
    *,
    occasion_definitions: Sequence[OccasionDefinition] = (),
    now: datetime | None = None,
) -> tuple[list[Event], list[OccasionBundle]]:
    """Partition regular events and assemble active and retained City Occasions.

    Definitions come from the run's sources, so the exporter and frontend never
    need an event-name allowlist. A discoverable definition is emitted even
    when its programme fetch failed, enabling summary-only degradation.
    """
    current = now.astimezone(BERLIN_TZ) if now is not None else datetime.now(BERLIN_TZ)
    definitions = collect_occasion_definitions(occasion_definitions)
    programme_by_id: dict[str, list[Event]] = {
        occasion_id: [] for occasion_id in definitions
    }
    regular_events: list[Event] = []

    for event in events:
        raw_occasion_id = event.metadata.get("occasion_id")
        occasion_id = (
            raw_occasion_id.strip() if isinstance(raw_occasion_id, str) else ""
        )
        if not occasion_id:
            matching_definitions = [
                definition
                for definition in definitions.values()
                if definition.start_date <= event.date.date() <= definition.end_date
                and names_occasion(
                    event,
                    definition.name,
                    [
                        definition.location,
                        definition.place.venue if definition.place else "",
                    ],
                )
            ]
            if len(matching_definitions) == 1:
                programme_by_id[matching_definitions[0].id].append(event)
            else:
                regular_events.append(event)
            continue

        if occasion_id not in definitions:
            logger.warning(
                "Event %r references unknown occasion %r; keeping it in radar",
                event.title,
                occasion_id,
            )
            regular_events.append(event)
            continue

        programme_by_id[occasion_id].append(event)

    bundles = [
        OccasionBundle(
            definition=definition,
            status=status,
            events=tuple(
                sorted(programme_by_id[occasion_id], key=lambda event: event.date)
            ),
        )
        for occasion_id, definition in definitions.items()
        if (status := occasion_lifecycle(definition, current)) is not None
    ]
    bundles.sort(
        key=lambda bundle: (bundle.definition.start_date, bundle.definition.name)
    )
    return regular_events, bundles
