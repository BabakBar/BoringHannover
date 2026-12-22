"""Capitol Hannover and Swiss Life Hall.

One operator runs both venues on the same website theme (HC-Kartenleger event
cards), so one class reads both. Each stays its own source, with its own
identity and counts.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, ClassVar

from bs4 import BeautifulSoup

from boringhannover.date_parsing import EventStart, parse_event_start
from boringhannover.models import Event
from boringhannover.sources.base import BaseSource, create_http_client, register_source


if TYPE_CHECKING:
    from datetime import datetime

    from bs4 import Tag


__all__ = ["CapitolSource", "SwissLifeHallSource"]

logger = logging.getLogger(__name__)


class HCVenueSource(BaseSource):
    """Scraper for one venue's page of HC-Kartenleger event cards.

    Attributes:
        source_key: The name the venue is registered under.
        BASE_URL: The venue's website, without a trailing slash.
        ADDRESS: The venue's street address.
    """

    source_type: ClassVar[str] = "concert"
    max_events: ClassVar[int | None] = 15

    source_key: ClassVar[str]
    BASE_URL: ClassVar[str]
    ADDRESS: ClassVar[str]

    SELECTOR_EVENT: ClassVar[str] = "a.hc-card-link-wrapper"
    SELECTOR_TITLE: ClassVar[str] = "h4, h3"
    SELECTOR_DATE: ClassVar[str] = "time"
    SELECTOR_SUBTITLE: ClassVar[str] = ".hc-card-subtitle, .subtitle, p"

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch the venue's event cards.

        Returns:
            List of Event objects with category="radar".

        Raises:
            httpx.RequestError: If the HTTP request fails.
        """
        logger.info("Fetching concerts from %s", self.source_name)

        with create_http_client() as client:
            response = client.get(f"{self.BASE_URL}/events/")
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")

        events = self._parse_events(soup)
        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    def _parse_events(self, soup: BeautifulSoup) -> list[Event]:
        """Parse each listed card; a card that cannot be read is counted."""
        cards = soup.select(self.SELECTOR_EVENT)
        return self.parse_items(
            cards[: self.max_events or len(cards)], self._parse_event
        )

    def _parse_event(self, card: Tag) -> Event:
        """Parse one card, raising when it lacks what an event needs."""
        title = str(card.get("title") or "").strip()
        if not title:
            title_elem = card.select_one(self.SELECTOR_TITLE)
            title = title_elem.get_text(strip=True) if title_elem else ""
        if not title:
            msg = "card has no title"
            raise ValueError(msg)

        start = self._parse_start(card)
        if start is None:
            msg = f"card has no readable date: {title}"
            raise ValueError(msg)

        # Only a sold-out notice is evidence; omitted means unknown.
        status = {"status": "sold_out"} if self._is_sold_out(card) else {}
        return Event(
            title=title,
            date=start.at,
            venue=self.source_name,
            url=self._absolute_url(card.get("href")),
            category="radar",
            metadata={
                **start.metadata(),
                "subtitle": self._extract_subtitle(card, title),
                "image_url": self._extract_image_url(card),
                **status,
                "event_type": "concert",
                "event_type_assumed": True,
                "address": self.ADDRESS,
            },
        )

    def _parse_start(self, card: Tag) -> EventStart | None:
        """Read the card's first performance.

        The visible date ("AB13JAN2027") leaves out the time; the element's
        datetime attribute has it ("13. Jan. 2027 20:00"), and it is the
        "Beginn" of the event's own page, not the doors.
        """
        date_elem = card.select_one(self.SELECTOR_DATE)
        if date_elem is None:
            return None
        return parse_event_start(
            str(date_elem.get("datetime") or ""), source_key=self.source_key
        ) or parse_event_start(
            date_elem.get_text(strip=True), source_key=self.source_key
        )

    def _absolute_url(self, raw_url: object) -> str:
        url = str(raw_url or "")
        return url if not url or url.startswith("http") else f"{self.BASE_URL}{url}"

    def _extract_subtitle(self, card: Tag, title: str) -> str:
        subtitle_elem = card.select_one(self.SELECTOR_SUBTITLE)
        subtitle = subtitle_elem.get_text(strip=True) if subtitle_elem else ""
        return subtitle if subtitle != title else ""

    def _extract_image_url(self, card: Tag) -> str:
        image = card.select_one("img")
        if image is None:
            return ""
        return self._absolute_url(image.get("src") or image.get("data-src"))

    @staticmethod
    def _is_sold_out(card: Tag) -> bool:
        if card.select_one(".sold-out, .ausverkauft, [class*='sold']"):
            return True
        text = card.get_text().lower()
        return "ausverkauft" in text or "sold out" in text


@register_source("capitol_hannover")
class CapitolSource(HCVenueSource):
    """https://www.capitol-hannover.de/events/"""

    source_key: ClassVar[str] = "capitol_hannover"
    source_name: ClassVar[str] = "Capitol Hannover"
    BASE_URL: ClassVar[str] = "https://www.capitol-hannover.de"
    ADDRESS: ClassVar[str] = "Schwarzer Bär 2, 30449 Hannover"


@register_source("swiss_life_hall")
class SwissLifeHallSource(HCVenueSource):
    """https://www.swisslife-hall.de/events/"""

    source_key: ClassVar[str] = "swiss_life_hall"
    source_name: ClassVar[str] = "Swiss Life Hall"
    BASE_URL: ClassVar[str] = "https://www.swisslife-hall.de"
    ADDRESS: ClassVar[str] = "Ferdinand-Wilhelm-Fricke-Weg 8, 30169 Hannover"
