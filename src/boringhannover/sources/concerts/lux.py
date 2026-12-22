"""First-party programme source for LUX Hannover."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from boringhannover.date_parsing import EventStart, parse_day, parse_start_time
from boringhannover.genre import normalize_genre
from boringhannover.models import Event
from boringhannover.sanitize import (
    MAX_DESCRIPTION_LENGTH,
    MAX_TITLE_LENGTH,
    sanitize_url,
    to_plain_text,
    truncate_text,
)
from boringhannover.sources.base import BaseSource, create_http_client, register_source


if TYPE_CHECKING:
    from datetime import datetime

    from bs4 import Tag

__all__ = ["LuxSource"]

logger = logging.getLogger(__name__)


@register_source("lux")
class LuxSource(BaseSource):
    """Scrape concerts and club nights from the official LUX programme."""

    source_name: ClassVar[str] = "LUX"
    source_type: ClassVar[str] = "concert"
    max_events: ClassVar[int | None] = 100

    URL: ClassVar[str] = "https://www.lux-linden.de/programm/"
    BASE_URL: ClassVar[str] = "https://www.lux-linden.de"
    ADDRESS: ClassVar[str] = "Schwarzer Bär 2, 30449 Hannover"
    _CANCELLED_MARKERS: ClassVar[tuple[str, ...]] = (
        "abgesagt",
        "entfällt",
        "ersatzlos gestrichen",
    )
    _POSTPONED_MARKERS: ClassVar[tuple[str, ...]] = ("verlegt", "verschoben")

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch and parse the official LUX programme."""
        logger.info("Fetching events from %s", self.source_name)

        with create_http_client() as client:
            response = client.get(self.URL)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")

        events = self._parse_events(soup, now)
        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    def _parse_events(
        self,
        soup: BeautifulSoup,
        now: datetime,
    ) -> list[Event]:
        """Parse unique, future programme cards."""
        events: list[Event] = []
        seen: set[tuple[str, datetime]] = set()

        for card in soup.select(".event-listing-element.event"):
            event = self._parse_event(card, now)
            if not event:
                continue

            key = (event.url, event.date)
            if key in seen:
                continue
            seen.add(key)
            events.append(event)

            if self.max_events and len(events) >= self.max_events:
                break

        return sorted(events, key=lambda event: event.date)

    def _parse_event(self, card: Tag, now: datetime) -> Event | None:
        """Parse one programme card; without a start time it lasts its whole day."""
        fields = self._extract_info_fields(card)
        notice_text = self._extract_notice_text(card, fields).casefold()
        # A changed card stays published, labelled with the change, so a
        # programme that already lists the performance learns of it.
        change: str | None = None
        if any(marker in notice_text for marker in self._CANCELLED_MARKERS):
            change = "cancelled"
        elif any(marker in notice_text for marker in self._POSTPONED_MARKERS):
            change = "postponed"

        title_element = card.select_one("h3.headline")
        if not title_element:
            return None
        title = to_plain_text(title_element.get_text(" ", strip=True), MAX_TITLE_LENGTH)
        if not title:
            return None

        link = title_element.find_parent("a")
        raw_url = str(link.get("href", "")).strip() if link else ""
        event_url = self._canonical_event_url(raw_url)
        if not event_url:
            return None

        day = parse_day(fields.get("am", ""), source_key="lux", now=now)
        if day is None:
            return None
        start = EventStart(day, parse_start_time(f"Beginn {fields.get('beginn', '')}"))
        if start.has_passed(now):
            return None

        description = self._extract_description(card)
        event_type = "party" if "clubnight" in (card.get("class") or []) else "concert"
        metadata: dict[str, str | int | list[str]] = {
            **start.metadata(),
            "event_type": event_type,
            "address": self.ADDRESS,
        }
        # A cancellation stays published, labelled. Only a sold-out notice is
        # evidence of ticket state; its absence leaves status unknown.
        if change:
            metadata["status"] = change
        elif "ausverkauft" in notice_text:
            metadata["status"] = "sold_out"

        if description:
            metadata["subtitle"] = truncate_text(description, 200)
            metadata["description"] = description

        image = card.select_one("img[src]")
        image_url = sanitize_url(str(image.get("src", ""))) if image else ""
        if image_url:
            metadata["image_url"] = image_url

        price = fields.get("vvk", "")
        if price and any(character.isdigit() for character in price):
            metadata["price"] = to_plain_text(price, 100)

        genre = normalize_genre(description)
        if genre:
            metadata["genre"] = genre
            metadata["genre_source"] = "programme_description"

        return Event(
            title=title,
            date=start.at,
            venue=self.source_name,
            url=event_url,
            category="radar",
            metadata=metadata,
        )

    def _extract_info_fields(self, card: Tag) -> dict[str, str]:
        fields: dict[str, str] = {}
        for row in card.select(".event-info-table > .row-fluid"):
            cells = row.find_all("div", recursive=False)
            if len(cells) < 2:
                continue
            label = cells[0].get_text(" ", strip=True).casefold()
            value = cells[1].get_text(" ", strip=True)
            if label and value:
                fields[label] = value
        return fields

    def _extract_description(self, card: Tag) -> str:
        element = card.select_one(".container > .span6 .alt-font p")
        if not element:
            return ""
        text = element.get_text(" ", strip=True)
        text = re.sub(r"\s*…\s*weiter\s*$", "", text, flags=re.IGNORECASE)
        return to_plain_text(text, MAX_DESCRIPTION_LENGTH)

    def _extract_notice_text(self, card: Tag, fields: dict[str, str]) -> str:
        notices = [
            element.get_text(" ", strip=True) for element in card.select("h5.alt-font")
        ]
        notices.extend(fields.values())
        return " ".join(notices)

    def _canonical_event_url(self, raw_url: str) -> str:
        url = sanitize_url(urljoin(self.BASE_URL, raw_url))
        if not url:
            return ""

        parsed = urlparse(url)
        if parsed.netloc.casefold() not in {"lux-linden.de", "www.lux-linden.de"}:
            return ""
        if not parsed.path.startswith(("/konzerte/", "/clubnight/")):
            return ""
        return url
