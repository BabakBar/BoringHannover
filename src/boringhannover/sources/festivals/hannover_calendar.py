"""Discovery-only source for official Hannover festival listings."""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from boringhannover.constants import BERLIN_TZ, OCCASION_LOOKAHEAD_DAYS
from boringhannover.date_parsing import log_unknown_month, lookup_german_month
from boringhannover.models import Event
from boringhannover.occasions import (
    Admission,
    OccasionDefinition,
    Occurrence,
    Place,
    ScheduleConfidence,
    SourceStatus,
)
from boringhannover.source_outcomes import IncompleteDiscoveryError, describe_error
from boringhannover.sources.base import BaseSource, create_http_client, register_source


__all__ = ["HannoverFestivalCalendarSource"]

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

_DATE_PATTERN = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
_LOAD_MORE_PATH = re.compile(
    r"/api/v1/view/(?P<view>\d+)/(?P<offset>\d+)/(?P<limit>\d+)/(?P<format>[a-z]+)"
)
_OUTSIDE_CITY_MARKERS = (
    "langenhagen",
    "pattensen",
    "poggenhagen",
    "region hannover",
    "springe",
    "völksen",
    "wennigsen",
)

# One Termine line, optionally followed by explicit weekdays.
_APPOINTMENT_PATTERN = re.compile(
    r"(?P<start>\d{1,2}\.\d{1,2}\.\d{4})(?:\s+bis\s+(?P<end>\d{1,2}\.\d{1,2}\.\d{4}))?"
    r"(?:\s+ab\s+(?P<from>\d{1,2}:\d{2})(?:\s+bis\s+(?P<to>\d{1,2}:\d{2}))?\s+Uhr)?"
)
_TIME_PATTERN = re.compile(r"(\d{1,2}):(\d{2})")
_CARD = "article.interesting-single.line-view-content"
_EXCLUSION_LABEL = "Die Veranstaltung findet nicht statt am:"
_MAX_SCHEDULE_DAYS = 366
_WEEKDAYS = (
    "montags",
    "dienstags",
    "mittwochs",
    "donnerstags",
    "freitags",
    "samstags",
    "sonntags",
)
_WEEKDAY = "(?:" + "|".join(_WEEKDAYS) + ")"
_WEEKDAY_TERM = re.compile(rf"({_WEEKDAY})(?:\s+bis\s+({_WEEKDAY}))?")
_WEEKDAY_LIST = re.compile(
    rf"{_WEEKDAY_TERM.pattern}(?:(?:\s*,\s*|\s+(?:und\s+)?){_WEEKDAY_TERM.pattern})*",
    re.I,
)
# hannover.de prefixes a changed entry's title with its status.
_STATUS_PREFIX = re.compile(
    r"(?P<marker>abgesagt|verschoben)\s*:\s*(?P<name>\S.*)", re.I
)
_LOOSE_DATE = (
    r"(?P<{p}day>\d{{1,2}})\.\s*"
    r"(?:(?P<{p}month>\d{{1,2}})\.|(?P<{p}month_name>[a-zäöü]+))"
    r"\s*(?P<{p}year>\d{{4}})?"
)
# The last two Ort lines of a postal address: "Straße 1A" and "30169 Hannover".
_POSTAL_LINE = re.compile(r"(?P<postal_code>\d{5})\s+(?P<locality>\S.*)")
# One entry price, "3 €", "3,50 €" or "€ 3"; anything qualified is unreadable.
_PRICE = re.compile(
    r"(?:(?P<euros>\d+)(?:[.,](?P<cents>\d{1,2}))?\s*€"
    r"|€\s*(?P<euros_after>\d+)(?:[.,](?P<cents_after>\d{1,2}))?)"
)
_FREE_PRICES = frozenset({"frei", "kostenlos", "eintritt frei"})
_FREE_ENTRY_STATEMENT = "Dies ist eine Veranstaltung mit freiem Eintritt"
# An explicit dated move: "vom 30. Juni auf den 12. Juli 2026 verschoben".
_RESCHEDULE_PATTERN = re.compile(
    rf"\bvom\s+{_LOOSE_DATE.format(p='old_')}\s+auf\s+(?:den\s+)?"
    rf"{_LOOSE_DATE.format(p='new_')}",
    re.I,
)


@dataclass(frozen=True, slots=True)
class _DetailSchedule:
    """Dates read from an official Termine row.

    A discrete schedule without occurrences means the source excludes every
    listed date; it is never discoverable. Source hours remain evidence even
    after parsing, so publication can recognize an unchanged schedule.
    """

    start_date: date
    end_date: date
    occurrences: tuple[Occurrence, ...]
    confidence: ScheduleConfidence
    hours_text: str


_GERMAN_LETTERS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})


def _last_segment(url: str) -> str:
    return urlparse(url).path.rstrip("/").rsplit("/", maxsplit=1)[-1]


def _ascii_slug(name: str) -> str:
    ascii_name = (
        unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    )
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.casefold()).strip("-")


@register_source("hannover_festival_calendar")
class HannoverFestivalCalendarSource(BaseSource):
    """Discover summary-only occasions from Hannover's official calendar."""

    source_name: ClassVar[str] = "Hannover Festival Calendar"
    source_type: ClassVar[str] = "occasion"
    enabled: ClassVar[bool] = True
    max_events: ClassVar[int | None] = None

    BASE_URL: ClassVar[str] = "https://www.hannover.de"
    CALENDAR_URL: ClassVar[str] = f"{BASE_URL}/Veranstaltungskalender/Feste-Festivals"
    MAX_LOAD_MORE_PAGES: ClassVar[int] = 10
    # Identify ourselves to the city's calendar with a contact; other sources
    # keep the shared browser User-Agent.
    USER_AGENT: ClassVar[str] = (
        "BoringHannover (+https://boringhannover.de/impressum/; "
        "https://github.com/BabakBar/BoringHannover)"
    )

    def fetch(self, *, now: datetime) -> list[Event]:
        """Return no timeline events; this source discovers parent occasions."""
        return []

    def discover_occasions(self, *, now: datetime) -> list[OccasionDefinition]:
        """Fetch and normalize the current official festival index.

        Returns the complete inventory, which is empty only when every card
        was read and none could be published. A listing that cannot be read
        at all, including one without any cards, raises.

        Raises:
            IncompleteDiscoveryError: If part of the listing could not be read:
                a page, an entry, or the location of an occasion inside the
                discovery horizon. It carries every occasion that was read, so
                a gap is never mistaken for an occasion that has ended.
        """
        with create_http_client(user_agent=self.USER_AGENT) as client:
            html, gaps = self._fetch_calendar_html(client, self.CALENDAR_URL)
            listed, unread = self._parse_calendar(html)
            occasions = [
                self._enrich_from_detail(client, occasion, now) for occasion in listed
            ]

        unlocated = [occasion.name for occasion in occasions if not occasion.location]
        if unlocated:
            logger.info("Skipped occasions without a location: %s", unlocated)
        # A location is required to publish, and only the listing or the detail
        # page supplies one. Inside the horizon, an occasion still without one
        # was not read, whatever the detail page answered; outside the city it
        # would never have been published.
        unresolved = [
            occasion
            for occasion in occasions
            if not occasion.location
            and self._within_horizon(occasion, now)
            and not self._is_outside_city(f"{occasion.name} {occasion.source_summary}")
        ]
        occasions = [
            occasion for occasion in occasions if self._is_publishable(occasion)
        ]
        logger.info(
            "Discovered %d City Occasions from %s",
            len(occasions),
            self.source_name,
        )

        if unread:
            gaps.append(f"{len(unread)} listing entries unreadable")
        if unresolved:
            gaps.append(f"{len(unresolved)} occasions without a location")
        if gaps:
            raise IncompleteDiscoveryError(occasions, "; ".join(gaps))
        return occasions

    def _fetch_calendar_html(
        self,
        client: httpx.Client,
        url: str,
    ) -> tuple[str, list[str]]:
        """Return every listing page's cards, and what could not be read.

        The listing renders ten cards; its "mehr" button pages through the
        rest via a JSON API. A failed first page raises. A later page's
        entries that are not cards are a gap, not an empty page. Paging that
        stops before the API's last page, on a failed or malformed page, a
        rejected load-more or next URL, or the page limit, keeps the cards
        already read and names the gap instead of passing for the end of the
        listing.
        """
        response = client.get(url)
        response.raise_for_status()
        pages = [response.text]

        gaps: list[str] = []
        try:
            load_more = self._parse_load_more_request(response.text, str(response.url))
            next_url, params = load_more if load_more is not None else (None, {})
            while next_url is not None:
                if len(pages) > self.MAX_LOAD_MORE_PAGES:
                    msg = "page limit reached before the last page"
                    raise ValueError(msg)
                response = client.get(next_url, params=params)
                response.raise_for_status()
                payload = response.json()
                entries = [
                    item for item in self._load_more_items(payload) if item.strip()
                ]
                pages.append("\n".join(entries))
                unreadable = sum(
                    BeautifulSoup(entry, "html.parser").select_one(_CARD) is None
                    for entry in entries
                )
                if unreadable:
                    gaps.append(
                        f"page {len(pages)}: {unreadable} of {len(entries)} "
                        "entries unreadable"
                    )
                raw_next = self._load_more_next(payload)
                if raw_next is None:
                    break
                next_url = self._load_more_url(
                    raw_next, str(response.url), continuation=True
                )
                if next_url is None:
                    msg = f"unexpected next URL {raw_next!r}"
                    raise ValueError(msg)
        except Exception as exc:
            gaps.append(
                f"pagination stopped after {len(pages)} pages: {describe_error(exc)}"
            )

        for gap in gaps:
            logger.warning("%s %s", self.source_name, gap)
        logger.info("Read %d listing pages from %s", len(pages), self.source_name)
        return "\n".join(pages), gaps

    @classmethod
    def _parse_load_more_request(
        cls,
        html: str,
        page_url: str,
    ) -> tuple[str, dict[str, str]] | None:
        """Mirror the official "mehr" button's first load-more request.

        Raises:
            ValueError: If the button points outside the listing's view API.
        """
        button = BeautifulSoup(html, "html.parser").select_one(
            "button.more-items[data-tile_query]"
        )
        if button is None:
            return None

        raw_url = str(button.get("data-tile_query"))
        url = cls._load_more_url(raw_url, page_url)
        if url is None:
            msg = f"unexpected load-more URL {raw_url!r}"
            raise ValueError(msg)

        params = {"identifiers": str(button.get("data-identi_query") or "")}
        sort_field = button.get("data-sort_field")
        sort_order = button.get("data-sort_order")
        if sort_field and sort_order:
            params |= {"sortField": str(sort_field), "sortOrder": str(sort_order)}
        return url, params

    @staticmethod
    def _load_more_items(payload: object) -> list[str]:
        """Return a successful load-more page's entries as HTML strings."""
        if not isinstance(payload, dict) or payload.get("success") is not True:
            msg = "Unsuccessful load-more response"
            raise ValueError(msg)

        items = payload.get("items")
        if not isinstance(items, list) or not all(
            isinstance(item, str) for item in items
        ):
            msg = "Malformed load-more items"
            raise ValueError(msg)
        return items

    @staticmethod
    def _load_more_next(payload: dict[str, object]) -> str | None:
        """Return a load-more page's raw next URL, or None on the last page.

        Read after the page's entries, so a broken continuation keeps them.
        """
        raw_next = payload.get("next")
        if payload.get("isLast") is True:
            return None
        if not isinstance(raw_next, str):
            msg = "Malformed load-more next URL"
            raise ValueError(msg)
        return raw_next

    @staticmethod
    def _load_more_url(
        raw_url: str,
        page_url: str,
        *,
        continuation: bool = False,
    ) -> str | None:
        """Resolve a load-more path on the same origin's view API.

        A continuation must stay on the current page's view, limit and format;
        only the offset may change.
        """
        url = urljoin(page_url, raw_url.strip())
        parsed, page = urlparse(url), urlparse(page_url)
        if (parsed.scheme, parsed.netloc) != (page.scheme, page.netloc):
            return None
        match = _LOAD_MORE_PATH.fullmatch(parsed.path)
        if match is None:
            return None
        if continuation:
            current = _LOAD_MORE_PATH.fullmatch(page.path)
            view = ("view", "limit", "format")
            if current is None or current.group(*view) != match.group(*view):
                return None
        return parsed._replace(query="", fragment="").geturl()

    def _parse_calendar(
        self,
        html: str,
    ) -> tuple[list[OccasionDefinition], list[str]]:
        """Parse stable line-view event cards from the official calendar.

        Returns the occasions and what could not be read: a card without a
        title, valid dates or an official link, and an official occasion link
        outside any card. Cards outside the city or linking off the calendar
        could never be published, so skipping them leaves nothing unread.
        Cards without a listing location are kept with an empty location so
        detail enrichment can read the official Ort row.

        Raises:
            ValueError: If the page has no cards. An empty season, a redesign
                that renders cards in the browser and an error page answering
                200 look the same, so none of them is a confirmed empty listing.
        """
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select(_CARD)
        if not cards:
            msg = "Listing has no cards"
            raise ValueError(msg)

        occasions: dict[str, OccasionDefinition] = {}
        unread: list[str] = []
        for card in cards:
            marker, title = self._split_status(
                self._text(card.select_one(".interesting-single__title"))
            )
            raw_dates = self._text(card.select_one(".date__duration"))
            dates = self._parse_dates(raw_dates)
            location = self._text(card.select_one(".date__category"))
            description = self._text(
                card.select_one(".interesting-single__description p")
            )
            link = card.select_one("a.content__read-more[href]")
            raw_href = link.get("href") if link is not None else None
            card.decompose()

            if self._is_outside_city(f"{title} {location} {description}"):
                continue
            if not title or dates is None or not isinstance(raw_href, str):
                unread.append(f"card {title or raw_href!r} with dates {raw_dates!r}")
                continue

            source_url = urljoin(self.BASE_URL, raw_href.strip())
            if not self._is_official_url(source_url):
                continue

            slug = self._slug_from_url(source_url)
            identity = self._identity_from_url(source_url)
            if not slug or not identity:
                unread.append(f"card {title!r}: no slug in {raw_href!r}")
                continue

            start_date, end_date = dates
            source_status, previous_start_date = self._source_status(
                marker, description, start_date
            )
            occasions.setdefault(
                identity,
                OccasionDefinition(
                    id=f"hannover-festivals:{identity}",
                    slug=slug,
                    former_slug=identity if identity != slug else "",
                    name=title,
                    kind="festival",
                    start_date=start_date,
                    end_date=end_date,
                    location=location,
                    source_url=source_url,
                    description="",
                    source_summary=description,
                    source_status=source_status,
                    previous_start_date=previous_start_date,
                ),
            )

        listing_path = f"{urlparse(self.CALENDAR_URL).path.rstrip('/')}/"
        for link in soup.select("a[href]"):
            url = urljoin(self.BASE_URL, str(link.get("href")).strip())
            if self._is_official_url(url) and urlparse(url).path.startswith(
                listing_path
            ):
                unread.append(f"link outside any card: {url}")

        for entry in unread:
            logger.warning("%s could not read %s", self.source_name, entry)
        return sorted(
            occasions.values(),
            key=lambda occasion: (occasion.start_date, occasion.name),
        ), unread

    def _enrich_from_detail(
        self,
        client: httpx.Client,
        occasion: OccasionDefinition,
        now: datetime,
    ) -> OccasionDefinition:
        """Read official detail rows for occasions inside the discovery horizon.

        Details are optional facts, so an unreadable detail page keeps the
        listing's own. Like load-more pages, the page is requested from the
        listing's origin.
        """
        if not self._within_horizon(occasion, now):
            return occasion

        listing = urlparse(self.CALENDAR_URL)
        detail_url = (
            urlparse(occasion.source_url)
            ._replace(scheme=listing.scheme, netloc=listing.netloc)
            .geturl()
        )
        try:
            response = client.get(detail_url)
            response.raise_for_status()
        except Exception as exc:
            logger.warning(
                "Could not read occasion details for %s: %s",
                occasion.source_url,
                exc,
            )
            return occasion
        return self._apply_detail(occasion, response.text)

    @staticmethod
    def _within_horizon(occasion: OccasionDefinition, now: datetime) -> bool:
        """Whether an occasion starts by the end of today's discovery horizon."""
        today = now.astimezone(BERLIN_TZ).date()
        return occasion.start_date <= today + timedelta(days=OCCASION_LOOKAHEAD_DAYS)

    @classmethod
    def _apply_detail(
        cls,
        occasion: OccasionDefinition,
        html: str,
    ) -> OccasionDefinition:
        """Apply official Termine dates, status and a missing location.

        A valid Termine row replaces the listing dates; a corrupt one keeps
        them without inventing appointments.
        """
        schedule = cls._parse_detail_schedule(html)
        if schedule is not None:
            occasion = replace(
                occasion,
                start_date=schedule.start_date,
                end_date=schedule.end_date,
                occurrences=schedule.occurrences,
                schedule_confidence=schedule.confidence,
                hours_text=schedule.hours_text,
            )

        soup = BeautifulSoup(html, "html.parser")
        marker = {
            "cancelled": "abgesagt",
            "postponed": "verschoben",
            "rescheduled": "verschoben",
        }.get(occasion.source_status or "")
        if marker is None:
            marker, _ = cls._split_status(
                cls._text(soup.select_one("h1.content-detail__title"))
            )
        summary = cls._text(soup.select_one(".content-detail__summary"))
        source_status, previous_start_date = cls._source_status(
            marker, f"{occasion.source_summary} {summary}", occasion.start_date
        )
        return replace(
            occasion,
            location=occasion.location or cls._parse_detail_location(html),
            source_status=source_status or occasion.source_status,
            previous_start_date=previous_start_date,
            place=cls._parse_detail_place(html) or occasion.place,
            admission=cls._parse_detail_admission(html) or occasion.admission,
        )

    @classmethod
    def _parse_detail_schedule(cls, html: str) -> _DetailSchedule | None:
        """Read appointments and exclusions from the official Termine row.

        An exact line (a date or range with optional hours) confirms every
        listed day; excluded days are removed first, so they never become an
        end. Explicit weekday lists and ranges restrict the confirmed days.
        Unrecognized qualifications only bound a source window: none of its
        days is confirmed, and the source wording becomes hours text. A row
        whose dates are all excluded is a known schedule without appointments.
        Invalid, reversed or contradictory dates reject the whole row.
        """
        cell = cls._detail_cell(html, "termine")
        if cell is None:
            return None

        positive: list[str] = []
        excluded: list[str] = []
        lines = positive
        for line in cls._cell_lines(cell):
            head, *tail = re.split(
                re.escape(_EXCLUSION_LABEL), line, maxsplit=1, flags=re.I
            )
            lines.append(head)
            if tail:
                lines = excluded
                lines.append(tail[0])

        excluded_dates: set[date] = set()
        for match in _DATE_PATTERN.finditer(" ".join(excluded)):
            excluded_day = cls._date(match.group(0))
            if excluded_day is None:
                return None
            excluded_dates.add(excluded_day)

        hours_lines = [line.strip() for line in positive if line.strip()]
        confirmed: dict[date, tuple[str | None, str | None]] = {}
        listed: list[date] = []
        bounds: list[date] = []
        exact = True
        for line in hours_lines:
            match = _APPOINTMENT_PATTERN.match(line)
            if match is None:
                # Dates after an unknown label ("...am:") may be exclusions.
                if _DATE_PATTERN.search(line) or line.endswith(":"):
                    return None
                exact = False
                continue
            if _DATE_PATTERN.search(line, match.end()):
                return None

            start = cls._date(match["start"])
            end = cls._date(match["end"]) if match["end"] else start
            start_time = cls._time(match["from"]) if match["from"] else None
            end_time = cls._time(match["to"], end=True) if match["to"] else None
            if (
                start is None
                or end is None
                or not 0 <= (end - start).days <= _MAX_SCHEDULE_DAYS
                or (match["from"] and start_time is None)
                or (match["to"] and end_time is None)
            ):
                return None
            if start_time is None or (end_time is not None and end_time <= start_time):
                end_time = None

            listed += [start, end]
            days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
            qualification = line[match.end() :].strip()
            weekdays = (
                cls._parse_weekdays(qualification) if qualification else set(range(7))
            )
            remaining = [
                day
                for day in days
                if day not in excluded_dates
                and (weekdays is None or day.weekday() in weekdays)
            ]
            if not remaining:
                continue
            if weekdays is None:
                exact = False
                bounds += [start, end]
                continue
            bounds += remaining
            for day in remaining:
                if confirmed.setdefault(day, (start_time, end_time)) != (
                    start_time,
                    end_time,
                ):
                    exact = False

        if not listed:
            return None
        hours_text = "; ".join(hours_lines)
        if excluded_dates:
            skipped = ", ".join(
                day.strftime("%d.%m.%Y") for day in sorted(excluded_dates)
            )
            hours_text = f"{hours_text}. {_EXCLUSION_LABEL} {skipped}"
        if not bounds:
            return _DetailSchedule(min(listed), max(listed), (), "discrete", hours_text)
        start_date, end_date = min(bounds), max(bounds)

        if not exact:
            return _DetailSchedule(start_date, end_date, (), "unknown", hours_text)

        span = (end_date - start_date).days + 1
        return _DetailSchedule(
            start_date=start_date,
            end_date=end_date,
            occurrences=tuple(
                Occurrence(day, *confirmed[day]) for day in sorted(confirmed)
            ),
            confidence="continuous" if len(confirmed) == span else "discrete",
            hours_text=hours_text,
        )

    @staticmethod
    def _parse_weekdays(value: str) -> set[int] | None:
        """Only explicit German weekday lists/ranges confirm recurrence."""
        value = value.casefold()
        if _WEEKDAY_LIST.fullmatch(value) is None:
            return None
        days: set[int] = set()
        for match in _WEEKDAY_TERM.finditer(value):
            start = _WEEKDAYS.index(match[1])
            end = _WEEKDAYS.index(match[2]) if match[2] else start
            days.update((start + n) % 7 for n in range((end - start) % 7 + 1))
        return days

    @staticmethod
    def _cell_lines(cell: Tag) -> list[str]:
        """Return a detail cell's block children as whitespace-normalized lines."""
        for line_break in cell.find_all("br"):
            line_break.replace_with(" ")
        lines: list[str] = []
        for child in cell.children:
            if isinstance(child, Tag):
                text = child.get_text(" ")
            elif isinstance(child, NavigableString) and not isinstance(child, Comment):
                text = str(child)
            else:
                continue
            if normalized := " ".join(text.split()):
                lines.append(normalized)
        return lines

    @staticmethod
    def _date(value: str) -> date | None:
        """Parse one DD.MM.YYYY date; None if it does not exist."""
        day, month, year = value.split(".")
        try:
            return date(int(year), int(month), int(day))
        except ValueError:
            return None

    @staticmethod
    def _time(value: str, *, end: bool = False) -> str | None:
        """Normalize a confirmed HH:MM time; 24:00 is valid only as an end."""
        match = _TIME_PATTERN.fullmatch(value)
        if match is None:
            return None
        hour, minute = int(match.group(1)), int(match.group(2))
        if minute > 59 or hour > 24 or (hour == 24 and (minute or not end)):
            return None
        return f"{hour:02d}:{minute:02d}"

    @staticmethod
    def _split_status(title: str) -> tuple[str | None, str]:
        """Split an official "Abgesagt:"/"Verschoben:" prefix from a title."""
        match = _STATUS_PREFIX.fullmatch(title.strip())
        if match is None:
            return None, title
        return match["marker"].casefold(), match["name"].strip()

    @classmethod
    def _source_status(
        cls,
        marker: str | None,
        text: str,
        start_date: date,
    ) -> tuple[SourceStatus | None, date | None]:
        """Return explicit source status and a verified rescheduling's old date.

        A postponement counts as rescheduled only when the text names a new
        date equal to the listed start and an original date with its own
        year, in either direction. An original year is never inferred.
        """
        if marker == "abgesagt":
            return "cancelled", None
        if marker != "verschoben":
            return None, None
        for match in _RESCHEDULE_PATTERN.finditer(text):
            if match["old_year"] is None:
                continue
            if cls._loose_date(match, "new_", start_date.year) != start_date:
                continue
            old = cls._loose_date(match, "old_", start_date.year)
            if old is not None and old != start_date:
                return "rescheduled", old
        return "postponed", None

    @classmethod
    def _loose_date(
        cls,
        match: re.Match[str],
        prefix: str,
        year: int,
    ) -> date | None:
        """Read a German numeric or month-name date from a reschedule match.

        ``year`` applies only when the date states none; the listed start
        supplies it for the new date, which must then equal that start.
        """
        month_name = match[f"{prefix}month_name"]
        month = (
            lookup_german_month(month_name)
            if month_name
            else int(match[f"{prefix}month"])
        )
        if month is None:
            log_unknown_month(
                month_name,
                source_key="hannover_festival_calendar",
                raw_value=match.group(0),
                field="previous_start" if prefix == "old_" else "rescheduled_start",
            )
            return None
        try:
            return date(
                int(match[f"{prefix}year"] or year), month, int(match[f"{prefix}day"])
            )
        except ValueError:
            return None

    @classmethod
    def _parse_detail_location(cls, html: str) -> str:
        """Return the official detail-page Ort row as one address line."""
        return ", ".join(cls._ort_lines(html))

    @classmethod
    def _parse_detail_place(cls, html: str) -> Place | None:
        """Return the Ort row as a postal address, or None if it is not one.

        The row reads [venue,] street, "PLZ locality". Public squares and
        pedestrian streets need no house number when the source supplies a
        separate venue line. With only two lines, require a number to avoid
        treating a venue plus postcode/locality as a street address.
        """
        lines = cls._ort_lines(html)
        if len(lines) < 2:
            return None
        postal = _POSTAL_LINE.fullmatch(lines[-1])
        street = lines[-2]
        if postal is None or (
            len(lines) == 2 and not any(character.isdigit() for character in street)
        ):
            return None
        return Place(
            street=street,
            postal_code=postal["postal_code"],
            locality=postal["locality"],
            venue=" ".join(lines[:-2]),
        )

    @classmethod
    def _parse_detail_admission(cls, html: str) -> tuple[Admission, ...]:
        """Read official entry prices in source order.

        Prices are a nested table under the Termine and Ort rows; a free
        event says so in one sentence instead. One unreadable row makes the
        whole entry unknown, so a condition is never dropped from a price.
        """
        soup = BeautifulSoup(html, "html.parser")
        admission: list[Admission] = []
        for row in soup.select(".details-table .table.details-table .detail-row"):
            cells = row.select(".detail-cell")
            label = cls._text(cells[0]) if len(cells) == 2 else ""
            raw_price = cls._text(cells[1]) if label else ""
            is_from = raw_price.casefold().startswith("ab ")
            price = (
                cls._price(raw_price[3:] if is_from else raw_price) if label else None
            )
            if price is None or (is_from and price == "free"):
                return ()
            admission.append(Admission(price=price, label=label, is_from=is_from))
        if admission:
            return tuple(admission)
        if any(
            cls._text(statement).rstrip(".") == _FREE_ENTRY_STATEMENT
            for statement in soup.select(".details-table > p")
        ):
            return (Admission(price="free"),)
        return ()

    @staticmethod
    def _price(value: str) -> str | None:
        """Normalize one listed price to "free" or English "€3.50" notation."""
        if value.casefold() in _FREE_PRICES:
            return "free"
        match = _PRICE.fullmatch(value)
        if match is None:
            return None
        euros = int(match["euros"] or match["euros_after"])
        cents = match["cents"] or match["cents_after"]
        return f"€{euros}.{cents.ljust(2, '0')}" if cents else f"€{euros}"

    @classmethod
    def _ort_lines(cls, html: str) -> list[str]:
        """Return the official Ort row's lines, whitespace-normalized."""
        cell = cls._detail_cell(html, "ort")
        if cell is None:
            return []
        for line_break in cell.find_all("br"):
            line_break.replace_with("\n")
        lines = (" ".join(line.split()) for line in cell.get_text(" ").split("\n"))
        return [line for line in lines if line]

    @classmethod
    def _detail_cell(cls, html: str, label: str) -> Tag | None:
        """Return the value cell of a labelled official detail row."""
        soup = BeautifulSoup(html, "html.parser")
        for row in soup.select(".details .detail-row"):
            cells = row.select(".detail-cell")
            if len(cells) >= 2 and cls._text(cells[0]).casefold() == label:
                return cells[1]
        return None

    @staticmethod
    def _parse_dates(value: str) -> tuple[date, date] | None:
        matches = _DATE_PATTERN.findall(value)
        if not matches:
            return None

        try:
            parsed = [
                date(int(year), int(month), int(day)) for day, month, year in matches
            ]
        except ValueError:
            return None

        if parsed[-1] < parsed[0]:
            return None
        return parsed[0], parsed[-1]

    @staticmethod
    def _text(element: object) -> str:
        get_text = getattr(element, "get_text", None)
        if not callable(get_text):
            return ""
        return " ".join(str(get_text(" ", strip=True)).split())

    @classmethod
    def _is_publishable(cls, occasion: OccasionDefinition) -> bool:
        """Require a known location inside the city after detail enrichment."""
        return bool(occasion.location) and not cls._is_outside_city(
            f"{occasion.name} {occasion.location} {occasion.source_summary}"
        )

    @staticmethod
    def _is_outside_city(location: str) -> bool:
        normalized = location.casefold()
        return any(marker in normalized for marker in _OUTSIDE_CITY_MARKERS)

    @staticmethod
    def _is_official_url(url: str) -> bool:
        parsed = urlparse(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname in {"hannover.de", "www.hannover.de"}
            and parsed.path.startswith("/Veranstaltungskalender/")
        )

    @staticmethod
    def _slug_from_url(url: str) -> str:
        """The public slug: German letters spelled out, "Weißekreuz" → "weissekreuz"."""
        name = unicodedata.normalize("NFC", unquote(_last_segment(url))).casefold()
        return _ascii_slug(name.translate(_GERMAN_LETTERS))

    @staticmethod
    def _identity_from_url(url: str) -> str:
        """The slug as first published, which dropped ß and the umlaut dots.

        Occasion ids are built from it, so it must never change.
        """
        return _ascii_slug(_last_segment(url))
