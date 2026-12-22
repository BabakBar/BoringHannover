"""ZAG Arena Hannover source.

Fetches upcoming concerts and events from ZAG Arena website.
Uses WordPress Event Manager (WPEM) selectors for HTML parsing.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, ClassVar

from bs4 import BeautifulSoup

from boringhannover.date_parsing import EventStart, parse_event_start


if TYPE_CHECKING:
    from datetime import datetime

    from bs4 import Tag
from boringhannover.models import Event
from boringhannover.sources.base import (
    BaseSource,
    create_http_client,
    register_source,
)


__all__ = ["ZAGArenaSource"]

logger = logging.getLogger(__name__)


@register_source("zag_arena")
class ZAGArenaSource(BaseSource):
    """Scraper for ZAG Arena Hannover.

    Fetches upcoming concerts and events from the venue website.
    Uses WordPress Event Manager (WPEM) plugin selectors.

    Website: https://www.zag-arena-hannover.de/veranstaltungen/

    Attributes:
        source_name: "ZAG Arena"
        source_type: "concert"
    """

    source_name: ClassVar[str] = "ZAG Arena"
    source_type: ClassVar[str] = "concert"
    max_events: ClassVar[int | None] = 15

    # Configuration
    URL: ClassVar[str] = "https://www.zag-arena-hannover.de/veranstaltungen/"
    BASE_URL: ClassVar[str] = "https://www.zag-arena-hannover.de"
    ADDRESS: ClassVar[str] = "Expo Plaza 7, 30539 Hannover"

    # CSS Selectors (WordPress Event Manager)
    SELECTOR_EVENT: ClassVar[str] = ".wpem-event-layout-wrapper"
    SELECTOR_TITLE: ClassVar[str] = ".wpem-heading-text"
    SELECTOR_DATE_TIME: ClassVar[str] = ".wpem-event-date-time-text"
    SELECTOR_DATE: ClassVar[str] = ".wpem-date"
    SELECTOR_MONTH: ClassVar[str] = ".wpem-month"
    SELECTOR_LINK: ClassVar[str] = "a.wpem-event-action-url"

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch concert events from ZAG Arena.

        Returns:
            List of Event objects with category="radar".

        Raises:
            httpx.RequestError: If the HTTP request fails.
        """
        logger.info("Fetching concerts from %s", self.source_name)

        with create_http_client() as client:
            response = client.get(self.URL)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")

        events = self._parse_events(soup, now)
        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    def _parse_events(self, soup: BeautifulSoup, now: datetime) -> list[Event]:
        """Parse each listed card; a card that cannot be read is counted."""
        cards = soup.select(self.SELECTOR_EVENT)
        return self.parse_items(
            cards[: self.max_events or len(cards)],
            lambda card: self._parse_event(card, now),
        )

    def _parse_event(self, item: Tag, now: datetime) -> Event:
        """Parse one card, raising when it lacks what an event needs."""
        title_elem = item.select_one(self.SELECTOR_TITLE)
        if not title_elem:
            msg = "card has no title"
            raise ValueError(msg)
        title = title_elem.get_text(strip=True)

        start = self._parse_start(item, now)
        if start is None:
            msg = f"card has no readable date: {title}"
            raise ValueError(msg)

        link_elem = item.select_one(self.SELECTOR_LINK)
        if not link_elem:
            msg = f"card has no link: {title}"
            raise ValueError(msg)
        href = link_elem.get("href")
        event_url = str(href) if href else ""
        if event_url and not event_url.startswith("http"):
            event_url = f"{self.BASE_URL}{event_url}"

        event_type = self._determine_event_type(event_url)
        return Event(
            title=title,
            date=start.at,
            venue=self.source_name,
            url=event_url,
            category="radar",
            metadata={
                **start.metadata(),
                "event_type": event_type,
                # "concert" is what a URL without a hint falls back to.
                "event_type_assumed": event_type == "concert",
                "image_url": self._extract_image_url(item),
                "address": self.ADDRESS,
            },
        )

    def _parse_start(self, item: Tag, now: datetime) -> EventStart | None:
        """Read the start from the date line ("31.12.2026 // 17:00").

        A card without one still shows its day and month as a calendar leaf,
        which names no year.
        """
        date_time_elem = item.select_one(self.SELECTOR_DATE_TIME)
        if date_time_elem:
            start = parse_event_start(
                date_time_elem.get_text(strip=True), source_key="zag_arena", now=now
            )
            if start is not None:
                return start

        leaf = [
            element.get_text(strip=True)
            for element in (
                item.select_one(self.SELECTOR_DATE),
                item.select_one(self.SELECTOR_MONTH),
            )
            if element
        ]
        return parse_event_start(" ".join(leaf), source_key="zag_arena", now=now)

    def _extract_image_url(self, item: Tag) -> str:
        """Extract image URL from event item.

        Args:
            item: BeautifulSoup Tag element.

        Returns:
            Image URL or empty string.
        """
        img_elem = item.select_one("img")
        if not img_elem:
            return ""

        src = img_elem.get("src") or img_elem.get("data-src")
        image_url = str(src) if src else ""
        if image_url and not image_url.startswith("http"):
            image_url = f"{self.BASE_URL}{image_url}"
        return image_url

    @staticmethod
    def _determine_event_type(url: str) -> str:
        """Determine event type from URL patterns.

        Args:
            url: Event URL.

        Returns:
            Event type string.
        """
        url_lower = url.lower()
        if "sport" in url_lower:
            return "sport"
        if "show" in url_lower or "comedy" in url_lower:
            return "show"
        return "concert"
