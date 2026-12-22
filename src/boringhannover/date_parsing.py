"""The one place that reads German dates and start times.

Adapters hand over the text a venue published and get back an
:class:`EventStart`: the Berlin day, and the start time only if the source
states one. Nothing here guesses. An unreadable or impossible date is None, a
doors time is not a start, and a row without a time says so.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Final, NamedTuple

from boringhannover.config import ENGLISH_MONTH_MAP, GERMAN_MONTH_MAP
from boringhannover.constants import BERLIN_TZ
from boringhannover.event_time import CONFIRMED_TIME, FALLBACK_TIME, has_started


logger = logging.getLogger(__name__)

__all__ = [
    "UNKNOWN_MONTH_TOKEN",
    "Clock",
    "EventStart",
    "log_unknown_month",
    "lookup_german_month",
    "parse_day",
    "parse_event_start",
    "parse_iso_start",
    "parse_start_time",
    "resolve_year",
]

UNKNOWN_MONTH_TOKEN: Final[str] = "unknown_month_token"
"""Reason code for a month token that has no supported mapping."""


def lookup_german_month(month_str: str) -> int | None:
    """Resolve a German month token without guessing or logging.

    Callers own the source context and must log a rejection with
    :func:`log_unknown_month` before dropping the occurrence.
    """
    return GERMAN_MONTH_MAP.get(month_str.strip().lower())


def log_unknown_month(
    month_str: str,
    *,
    source_key: str,
    raw_value: str,
    field: str = "start",
) -> None:
    """Log an unknown month with the complete source date value.

    Args:
        month_str: Month token extracted from ``raw_value``.
        source_key: Registered source identifier.
        raw_value: Short raw date field, not an HTML document or page body.
        field: Logical date field being parsed.
    """
    normalized_token = month_str.strip().lower()
    failure = {
        "code": UNKNOWN_MONTH_TOKEN,
        "sourceKey": source_key,
        "field": field,
        "rawValue": raw_value,
        "normalizedToken": normalized_token,
    }
    logger.warning(
        "Rejected unparseable date component: %s",
        failure,
        extra={"date_parse_failure": failure},
    )


UNTIMED_SORT_TIME: Final[time] = time(20, 0)
"""Where a row without a stated time sorts within its day; never displayed."""

LISTING_GRACE: Final[timedelta] = timedelta(days=30)
"""How long a venue may still list a past day before it means next year's."""


class Clock(NamedTuple):
    """A stated time of day. 24:00 is the end of the listing day."""

    hour: int
    minute: int

    @classmethod
    def of(cls, hour: int, minute: int) -> Clock | None:
        """Return the time, or None if no clock shows it."""
        in_day = 0 <= hour < 24 and 0 <= minute < 60
        return cls(hour, minute) if in_day or (hour, minute) == (24, 0) else None

    def __str__(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"


@dataclass(frozen=True, slots=True)
class EventStart:
    """When an event starts, as far as its source says."""

    day: date
    clock: Clock | None = None

    @classmethod
    def from_datetime(cls, moment: datetime) -> EventStart:
        """Read a stated moment in Berlin time; a naive one is Berlin already."""
        if moment.utcoffset() is not None:
            moment = moment.astimezone(BERLIN_TZ)
        return cls(moment.date(), Clock(moment.hour, moment.minute))

    @property
    def confidence(self) -> str:
        """Whether the source stated the time."""
        return CONFIRMED_TIME if self.clock is not None else FALLBACK_TIME

    @property
    def at(self) -> datetime:
        """The Berlin moment to sort and filter by.

        Venues list a "24 Uhr" party under the evening it belongs to, so it
        keeps that day and sorts last in it.
        """
        if self.clock is None:
            clock = UNTIMED_SORT_TIME
        elif self.clock.hour == 24:
            clock = time(23, 59)
        else:
            clock = time(*self.clock)
        return datetime.combine(self.day, clock, tzinfo=BERLIN_TZ)

    def has_passed(self, now: datetime) -> bool:
        """Whether the event has started; without a time, whether its day is over."""
        return has_started(self.at, now, fallback_time=self.clock is None)

    def metadata(self) -> dict[str, str]:
        """The event metadata that states the time, or that there is none."""
        if self.clock is None:
            return {"time_confidence": FALLBACK_TIME}
        return {"time": str(self.clock), "time_confidence": CONFIRMED_TIME}


def resolve_year(month: int, day: int, now: datetime) -> date | None:
    """Place a day listed without a year, relative to the run's clock.

    Venues list upcoming events, so this is the first such day that is not
    more than LISTING_GRACE in the past: in December "05.01." is next month,
    and in January a leftover "30.12." is last month rather than next winter.
    """
    today = now.astimezone(BERLIN_TZ).date()
    for year in (today.year - 1, today.year, today.year + 1):
        candidate = _date_or_none(year, month, day)
        if candidate is not None and candidate >= today - LISTING_GRACE:
            return candidate
    return None


def _date_or_none(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


_ISO_DAY: Final = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_NUMERIC_DAY: Final = re.compile(
    r"(?<!\d)(?<!\d\.)(\d{1,2})\.\s?(\d{1,2})\.(\d{4}|\d{2})?(?!\d)"
)
# "22. November 2025", "27 January", "AB22NOV2025"; "20 Uhr" is no date.
_NAMED_DAY: Final = re.compile(
    r"(?<![\d.:])(\d{1,2})\.?\s*(?!Uhr)([A-Za-zÄÖÜäöü]{3,})\.?\s*(\d{4})?(?!\d)",
    re.IGNORECASE,
)


def parse_day(
    text: str, *, source_key: str, now: datetime | None = None
) -> date | None:
    """Read the first date in ``text``, or None if there is no valid one.

    Args:
        text: A short date field, with or without surrounding words.
        source_key: Registered source identifier, to make a rejected month
            traceable to its source.
        now: The run's clock, which places a date that names no year. Without
            it such a date is unreadable.
    """
    if match := _ISO_DAY.search(text):
        year, month, day = (int(part) for part in match.groups())
        return _date_or_none(year, month, day)

    if match := _NUMERIC_DAY.search(text):
        return _place(int(match[1]), int(match[2]), match[3], now)

    matches = list(_NAMED_DAY.finditer(text))
    for match in matches:
        token = match[2].lower()
        month = lookup_german_month(token) or ENGLISH_MONTH_MAP.get(token)
        if month is not None:
            return _place(int(match[1]), month, match[3], now)
    if matches:
        log_unknown_month(matches[0][2], source_key=source_key, raw_value=text)
    return None


def _place(day: int, month: int, year: str | None, now: datetime | None) -> date | None:
    if year is not None:
        full_year = int(year) + (2000 if len(year) == 2 else 0)
        return _date_or_none(full_year, month, day)
    return resolve_year(month, day, now) if now is not None else None


# One token is a label or a time. A combined label ("Einlass / Beginn") is one
# token. The end of a range is no time of its own ("22:00-10:00", "bis 23 Uhr"),
# and digits that run on belong to a date or a price ("20.11.2025", "30,00 €").
_LABEL: Final = (
    r"(?:Beginn(?:t|en|zeit)?|Einla(?:ss|ß)|Doors|Ende|VVK|AK|Abendkasse|Vorverkauf)\b"
)
_TIME_TOKENS: Final = re.compile(
    rf"\b(?P<label>{_LABEL}(?:\s*[/&+]\s*{_LABEL})*)"
    r"|(?<![\d.,:])(?<!bis\s)(?P<hour>\d{1,2})(?:(?P<mark>[:.])(?P<minute>\d{2}))?(?!\d)"
    r"(?:\s*(?:-|\u2013|bis)\s*\d{1,2}(?:[:.]\d{2})?(?!\d))?"
    r"(?P<uhr>\s*Uhr\b)?"
    r"(?!\s*(?:€|EUR\b|Euro\b)|[.,:]\d)",
    re.IGNORECASE,
)
_DOORS_OR_START: Final = re.compile(r"Beginn|Einla|Doors", re.IGNORECASE)
_LINE_BREAK: Final = re.compile(r"[\n|]")
# What may stand between a label and its time, even across a line break.
_LABEL_GAP: Final = re.compile(
    r"[\s:|/.,()\u2013-]*(?:(?:um|ab|ca|gegen)\b[\s:.]*)*", re.IGNORECASE
)


def parse_start_time(text: str, *, labelled: bool = False) -> Clock | None:
    """Read the stated start time from ``text``, or None if it states none.

    "Beginn" wins over any other time. A time that belongs to "Einlass",
    "Ende" or the box office is never a start. A time without a label counts,
    unless ``labelled`` is set: use that for text that mentions other times.
    """
    tokens = [
        match
        for match in _TIME_TOKENS.finditer(text)
        # A bare number is no time, and "20.10." is a date.
        if match["label"]
        or match["uhr"]
        or (match["minute"] and not text.startswith(".", match.end()))
    ]
    # "19 Uhr Einlass, 20 Uhr Beginn" puts each label after its time.
    label_follows = (
        bool(tokens)
        and not tokens[0]["label"]
        and bool(_DOORS_OR_START.match(tokens[-1]["label"] or ""))
    )

    unlabelled: Clock | None = None
    for index, token in enumerate(tokens):
        if token["label"]:
            continue
        clock = Clock.of(int(token["hour"]), int(token["minute"] or 0))
        if clock is None:
            continue
        neighbour = index + 1 if label_follows else index - 1
        label = tokens[neighbour] if 0 <= neighbour < len(tokens) else None
        if label is not None and label["label"] and _governs(text, label, token):
            if "beginn" in label["label"].lower():
                return clock
        # "20.10" alone is as likely a date or a price.
        elif token["uhr"] or token["mark"] == ":":
            unlabelled = unlabelled or clock
    return None if labelled else unlabelled


def _governs(text: str, label: re.Match[str], clock: re.Match[str]) -> bool:
    """Whether a label is about the time next to it.

    It is when they share a line, or when a line break or filler is all that
    keeps a label from the time after it.
    """
    if label.start() > clock.start():
        return not _LINE_BREAK.search(text, clock.end(), label.start())
    gap = text[label.end() : clock.start()]
    return bool(_LABEL_GAP.fullmatch(gap)) or not _LINE_BREAK.search(gap)


def parse_event_start(
    text: str,
    *,
    source_key: str,
    now: datetime | None = None,
) -> EventStart | None:
    """Read a date and, if stated, a start time from one piece of text."""
    day = parse_day(text, source_key=source_key, now=now)
    if day is None:
        return None
    return EventStart(day, parse_start_time(text))


def parse_iso_start(value: str) -> EventStart | None:
    """Read a machine-readable start in Berlin time, or None if it is invalid.

    Feeds write midnight when their editor entered a date only, so midnight
    states no time.
    """
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    start = EventStart.from_datetime(moment)
    return start if start.clock != (0, 0) else EventStart(start.day)
