"""Béi Chéz Heinz Hannover source.

Fetches upcoming concerts from Béi Chéz Heinz - Hannover's legendary
basement club in the Linden district. Known for punk, indie, metal, and
alternative music since 1990.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, ClassVar

from bs4 import BeautifulSoup


if TYPE_CHECKING:
    from datetime import datetime

    from bs4 import Tag

from boringhannover.date_parsing import EventStart, parse_day, parse_start_time
from boringhannover.genre import normalize_genre
from boringhannover.models import Event
from boringhannover.sources.base import BaseSource, create_http_client, register_source


__all__ = ["BeiChezHeinzSource"]

logger = logging.getLogger(__name__)


@register_source("bei_chez_heinz")
class BeiChezHeinzSource(BaseSource):
    """Scraper for Béi Chéz Heinz Hannover.

    Fetches upcoming concerts from the legendary basement club.
    Filters for "_Konzert_" category to focus on live music.

    Website: https://www.beichezheinz.de/programm

    Attributes:
        source_name: "Béi Chéz Heinz"
        source_type: "concert"
    """

    source_name: ClassVar[str] = "Béi Chéz Heinz"
    source_type: ClassVar[str] = "concert"
    max_events: ClassVar[int | None] = 20

    # Configuration
    URL: ClassVar[str] = "https://www.beichezheinz.de/programm"
    BASE_URL: ClassVar[str] = "https://www.beichezheinz.de"
    ADDRESS: ClassVar[str] = "Liepmannstraße 7b, 30453 Hannover"

    # Categories: Konzert, Party & Disco, Spiel & Spaß, Kleinkunst
    CONCERT_CATEGORY: ClassVar[str] = "Konzert"

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch concert events from Béi Chéz Heinz.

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

        events = self._parse_events(soup)
        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    def _parse_events(self, soup: BeautifulSoup) -> list[Event]:
        """Parse all concert events from the page.

        Args:
            soup: Parsed HTML document.

        Returns:
            List of parsed Event objects (concerts only).
        """
        events: list[Event] = []

        # Events are in div.pane containers
        event_panes = soup.find_all("div", class_="pane")

        for pane in event_panes:
            # Check if this pane has a title (h3)
            title_elem = pane.find("h3")
            if not title_elem:
                continue

            # Check category - only process concerts
            category_elem = pane.find("h4")
            if not category_elem:
                continue

            category_text = category_elem.get_text(strip=True)
            if self.CONCERT_CATEGORY not in category_text:
                continue

            event = self._parse_event(pane)
            if event:
                events.append(event)
                if self.max_events and len(events) >= self.max_events:
                    break

        return events

    def _parse_event(self, pane: Tag) -> Event | None:
        """Parse a single event from a pane div.

        Args:
            pane: BeautifulSoup Tag element (div.pane).

        Returns:
            Parsed Event or None if parsing fails.
        """
        try:
            # Extract title from h3
            title_elem = pane.find("h3")
            if not title_elem:
                return None

            # Get title text, prefer link text if available
            title_link = title_elem.find("a")
            if title_link:
                title = title_link.get_text(strip=True)
                href_raw = title_link.get("href", "")
                href = str(href_raw) if href_raw else ""
            else:
                title = title_elem.get_text(strip=True)
                href = ""

            if not title:
                return None

            # Build event URL - href format: programm/YYYY-MM-DD/ID
            if href and not href.startswith("http"):
                event_url = f"{self.BASE_URL}/{href}"
            else:
                event_url = href or self.URL

            # Get info section for time and price
            info_elem = pane.find("div", class_="bch-event-info")
            info_text = (
                info_elem.get_text(separator=" | ", strip=True) if info_elem else ""
            )
            start = self._parse_start(href, info_text)
            if start is None:
                return None

            # Extract price info
            price = self._extract_price(info_text)

            # Extract genre from title if present (e.g., "FREUDE (Alternative / Österreich)")
            raw_genre = self._extract_genre(title)
            genre = normalize_genre(raw_genre) if raw_genre else None

            metadata: dict[str, str | int | list[str]] = {
                **start.metadata(),
                "price": price,
                "event_type": "concert",
                "address": self.ADDRESS,
            }
            if genre:
                metadata["genre"] = genre
                metadata["genre_source"] = "title_pattern"
            elif raw_genre:
                metadata["genre_raw"] = raw_genre

            return Event(
                title=title,
                date=start.at,
                venue=self.source_name,
                url=event_url,
                category="radar",
                metadata=metadata,
            )

        except Exception as exc:
            logger.debug("Error parsing %s event: %s", self.source_name, exc)
            return None

    def _parse_start(self, href: str, info_text: str) -> EventStart | None:
        """Read the day from the URL ("programm/2025-11-22/…"), else the text.

        Only a labelled start counts: the box office line may say
        "bis 23:30 Uhr mit Gutschein".
        """
        day = parse_day(href, source_key="bei_chez_heinz") or parse_day(
            info_text, source_key="bei_chez_heinz"
        )
        if day is None:
            return None
        return EventStart(day, parse_start_time(info_text, labelled=True))

    def _extract_price(self, text: str) -> str:
        """Extract price information from event text.

        Args:
            text: Full text content.

        Returns:
            Price string or empty string.
        """
        # Look for "Abendkasse:" or price patterns
        price_patterns = [
            r"Abendkasse[:\s]*([^|]+)",
            r"(\d+[,.]?\d*\s*€)",
            r"(Eintritt frei)",
            r"(Ein Hut geht rum)",
        ]

        for pattern in price_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip()

        return ""

    def _extract_genre(self, title: str) -> str:
        """Extract genre from title if present in parentheses.

        Example: "FREUDE (Alternative / Österreich)" -> "Alternative"

        Args:
            title: Event title.

        Returns:
            Genre string or empty string.
        """
        match = re.search(r"\(([^)]+)\)", title)
        if match:
            genre_text = match.group(1)
            # Take first part before "/" or ","
            return re.split(r"[/,]", genre_text)[0].strip()
        return ""
