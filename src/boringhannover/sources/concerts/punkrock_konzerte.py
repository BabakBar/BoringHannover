"""Punkrock-Konzerte source: punk and hardcore gigs in Hannover.

The listing reaches as far as Braunschweig and Hameln. Those gigs are left out:
a row shows only its venue, so a reader would take it for one in Hannover.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, ClassVar

from bs4 import BeautifulSoup

from boringhannover.date_parsing import EventStart, parse_day, parse_iso_start
from boringhannover.models import Event
from boringhannover.sources.base import BaseSource, create_http_client, register_source


if TYPE_CHECKING:
    from datetime import datetime

    from bs4 import Tag
    from httpx import Client

__all__ = ["PunkrockKonzerteSource"]

logger = logging.getLogger(__name__)


@register_source("punkrock_konzerte")
class PunkrockKonzerteSource(BaseSource):
    """Scraper for punkrock-konzerte.de Hannover listings.

    Website: https://www.punkrock-konzerte.de/gigs-termine-hannover/

    Attributes:
        source_name: "Punkrock-Konzerte"
        source_type: "concert"
    """

    source_name: ClassVar[str] = "Punkrock-Konzerte"
    source_type: ClassVar[str] = "concert"
    max_events: ClassVar[int | None] = None
    lists_other_venues: ClassVar[bool] = True

    URL: ClassVar[str] = "https://www.ce.punkrock-konzerte.de/gigs-termine-hannover/"
    ARMINIA_VENUE: ClassVar[str] = "SV Arminia Vereinsgaststätte"
    ARMINIA_ADDRESS: ClassVar[str] = "Bischofsholer Damm 119, 30173 Hannover"
    STUMPF_VENUE: ClassVar[str] = "Stumpf"
    STUMPF_ADDRESS: ClassVar[str] = "Welfengarten 2c, 30167 Hannover"
    _ARMINIA_ALIASES: ClassVar[frozenset[str]] = frozenset(
        {
            "arminia vereinslokal",
            "sv arminia",
            "sv arminia vereinsgaststätte",
            "vereinsgaststätte sv arminia",
            "vereinsgaststätte des sv arminia",
            "vereinskneipe des sv arminia",
        }
    )
    _VENUE_ADDRESSES: ClassVar[dict[str, str]] = {
        ARMINIA_VENUE: ARMINIA_ADDRESS,
        STUMPF_VENUE: STUMPF_ADDRESS,
    }
    _FIRST_PARTY_COVERED_VENUES: ClassVar[frozenset[str]] = frozenset(
        {
            "lux",
            "lux club",
        }
    )

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch punk/hardcore concerts from punkrock-konzerte.de.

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
            events = self._parse_events(soup, now, client)

        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    def _parse_events(
        self,
        soup: BeautifulSoup,
        now: datetime,
        client: Client | None = None,
    ) -> list[Event]:
        """Parse all events from the Hannover listings page.

        Args:
            soup: Parsed HTML document.

        Returns:
            List of parsed Event objects.
        """
        events: list[Event] = []

        for row in soup.select(
            "div.row[itemscope][itemtype='http://schema.org/Event']"
        ):
            event = self._parse_event(row, now, client)
            if event:
                events.append(event)
                if self.max_events and len(events) >= self.max_events:
                    break

        return events

    def _parse_event(
        self, row: Tag, now: datetime, client: Client | None = None
    ) -> Event | None:
        """Parse a single event row.

        Args:
            row: BeautifulSoup Tag element for one event.

        Returns:
            Parsed Event or None if parsing fails.
        """
        try:
            title = self._extract_title(row)
            if not title:
                return None

            start = self._extract_start(row)
            if start is None or start.has_passed(now):
                return None

            venue = self._normalize_venue(self._extract_venue(row)) or self.source_name
            if venue.casefold() in self._FIRST_PARTY_COVERED_VENUES:
                return None
            city = self._extract_city(row)
            if city != "Hannover":
                return None
            address = self._VENUE_ADDRESSES.get(venue, city)
            url = self._extract_url(row) or self.URL
            if start.clock is None:
                start = self._fetch_confirmed_start(client, url) or start

            return Event(
                title=title,
                date=start.at,
                venue=venue,
                url=url,
                category="radar",
                metadata={
                    **start.metadata(),
                    "event_type": "concert",
                    "genre": "Punk / Hardcore",
                    "genre_source": "source_implicit",
                    "address": address,
                },
            )

        except Exception as exc:
            logger.debug("Error parsing %s event: %s", self.source_name, exc)
            return None

    def _extract_title(self, row: Tag) -> str:
        title_elem = row.find("span", class_="b")
        if not title_elem:
            return ""
        return title_elem.get_text(strip=True)

    def _extract_venue(self, row: Tag) -> str:
        venue_elem = row.select_one("[itemprop='location'] [itemprop='name']")
        if not venue_elem:
            return ""
        return venue_elem.get_text(strip=True)

    def _normalize_venue(self, venue: str) -> str:
        if venue.casefold() in self._ARMINIA_ALIASES:
            return self.ARMINIA_VENUE
        return venue

    def _extract_city(self, row: Tag) -> str:
        city_elem = row.select_one("[itemprop='location'] [itemprop='address']")
        if not city_elem:
            return ""
        return city_elem.get_text(strip=True)

    def _extract_url(self, row: Tag) -> str:
        """The gig's own page. A row without one states an unrelated listing."""
        link = row.select_one("a.info")
        return str(link["href"]) if link and link.get("href") else ""

    def _extract_start(self, row: Tag) -> EventStart | None:
        start_meta = row.select_one("meta[itemprop='startDate']")
        if start_meta and start_meta.get("content"):
            start = parse_iso_start(str(start_meta["content"]))
            if start is not None:
                return start

        date_box = row.find("div", class_="dateBox")
        if not date_box:
            return None
        day = parse_day(
            date_box.get_text(" ", strip=True), source_key="punkrock_konzerte"
        )
        return EventStart(day) if day is not None else None

    def _fetch_confirmed_start(
        self, client: Client | None, url: str
    ) -> EventStart | None:
        """Fetch confirmed time from known first-party event detail pages."""
        if client is None or "kulturpalast-hannover.de/event/" not in url:
            return None

        try:
            response = client.get(url)
            response.raise_for_status()
        except Exception as exc:
            logger.debug("Failed to enrich Punkrock event time from %s: %s", url, exc)
            return None

        return self._parse_kulturpalast_start(response.text)

    def _parse_kulturpalast_start(self, html: str) -> EventStart | None:
        soup = BeautifulSoup(html, "html.parser")
        for script in soup.find_all("script", type="application/ld+json"):
            if not script.string:
                continue
            match = re.search(r'"startDate"\s*:\s*"([^"]+)"', script.string)
            start = parse_iso_start(match.group(1)) if match else None
            if start is not None and start.clock is not None:
                return start

        return None
