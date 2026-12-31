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
    """Fetch events from https://www.zag-arena-hannover.de/veranstaltungen/"""

    source_name: ClassVar[str] = "ZAG Arena"
    source_type: ClassVar[str] = "concert"

    BASE_URL: ClassVar[str] = "https://www.zag-arena-hannover.de"
    # What the page's "load more" button calls; the page itself shows nine cards.
    LISTING_PATH: ClassVar[str] = (
        "/em-ajax/get_listings/?per_page=50&orderby=event_start_date&order=ASC"
    )
    # The cards do not name the venue's category, its REST API does.
    CATEGORY_PATH: ClassVar[str] = (
        "/wp-json/wp/v2/event_listing?per_page=100&_fields=link,class_list"
    )
    CATEGORY_TYPES: ClassVar[dict[str, str]] = {
        "event_listing_category-konzert": "concert",
        "event_listing_category-show": "show",
        "event_listing_category-sport": "sport",
    }
    ADDRESS: ClassVar[str] = "Expo Plaza 7, 30539 Hannover"

    # CSS Selectors (WordPress Event Manager)
    SELECTOR_EVENT: ClassVar[str] = ".wpem-event-layout-wrapper"
    SELECTOR_TITLE: ClassVar[str] = ".wpem-heading-text"
    SELECTOR_DATE_TIME: ClassVar[str] = ".wpem-event-date-time-text"
    SELECTOR_DATE: ClassVar[str] = ".wpem-date"
    SELECTOR_MONTH: ClassVar[str] = ".wpem-month"
    SELECTOR_LINK: ClassVar[str] = "a.wpem-event-action-url"

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch the upcoming listing and the venue's category for each event."""
        with create_http_client() as client:
            listing = client.get(f"{self.BASE_URL}{self.LISTING_PATH}")
            listing.raise_for_status()
            categories = client.get(f"{self.BASE_URL}{self.CATEGORY_PATH}")
            categories.raise_for_status()

        types = {
            item["link"]: self.CATEGORY_TYPES[name]
            for item in categories.json()
            for name in item["class_list"]
            if name in self.CATEGORY_TYPES
        }
        soup = BeautifulSoup(listing.json()["html"], "html.parser")
        events = self._parse_events(soup, now, types)
        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    def _parse_events(
        self, soup: BeautifulSoup, now: datetime, types: dict[str, str]
    ) -> list[Event]:
        """Parse each listed card; a card that cannot be read is counted."""
        return self.parse_items(
            soup.select(self.SELECTOR_EVENT),
            lambda card: self._parse_event(card, now, types),
        )

    def _parse_event(self, item: Tag, now: datetime, types: dict[str, str]) -> Event:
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

        event_type = types.get(event_url)
        return Event(
            title=title,
            date=start.at,
            venue=self.source_name,
            url=event_url,
            category="radar",
            metadata={
                **start.metadata(),
                "event_type": event_type or "concert",
                "event_type_assumed": event_type is None,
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
