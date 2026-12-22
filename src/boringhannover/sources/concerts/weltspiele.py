"""Weltspiele (Weidendamm) Hannover source.

Fetches upcoming events from the Weltspiele club program.
Program list provides day/month and tags; event pages provide time.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from bs4 import BeautifulSoup, Tag

from boringhannover.date_parsing import EventStart, parse_day, parse_event_start
from boringhannover.models import Event
from boringhannover.sources.base import BaseSource, create_http_client, register_source


if TYPE_CHECKING:
    from datetime import date, datetime


__all__ = ["WeltspieleSource"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ProgramEntry:
    title: str
    day: date
    url: str
    tag: str | None
    lineup: str | None


@register_source("weltspiele")
class WeltspieleSource(BaseSource):
    """Scraper for Weltspiele Club (Weidendamm 8) in Hannover.

    Website: https://weltspiele.club/programm/

    Attributes:
        source_name: "Weltspiele"
        source_type: "concert"
    """

    source_name: ClassVar[str] = "Weltspiele"
    source_type: ClassVar[str] = "concert"
    max_events: ClassVar[int | None] = 30

    PROGRAM_URL: ClassVar[str] = "https://weltspiele.club/programm/"
    BASE_URL: ClassVar[str] = "https://weltspiele.club"
    ADDRESS: ClassVar[str] = "Weidendamm 8, 30167 Hannover"

    SELECTOR_MONTH: ClassVar[str] = "div.program-month"
    SELECTOR_MONTH_TITLE: ClassVar[str] = ".program-month-title"
    SELECTOR_EVENT: ClassVar[str] = "li.program-event"
    SELECTOR_DAY: ClassVar[str] = ".program-event-header .in-brackets"
    SELECTOR_TAG: ClassVar[str] = ".program-event-tag"
    SELECTOR_TITLE: ClassVar[str] = "div.underline"
    SELECTOR_LINEUP: ClassVar[str] = ".program-event-place .underline-rich-text-box"
    SELECTOR_SHOW_DATE: ClassVar[str] = ".show-date"
    SELECTOR_EVENT_TITLE: ClassVar[str] = "h1.event-title"

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch club events from Weltspiele.

        Returns:
            List of Event objects with category="radar".
        """
        logger.info("Fetching concerts from %s", self.source_name)

        with create_http_client() as client:
            response = client.get(self.PROGRAM_URL)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            program_entries = self._parse_program(soup, now)

            events: list[Event] = []
            for entry in program_entries:
                events.append(self._build_event(client, entry, now))
                if self.max_events and len(events) >= self.max_events:
                    break

        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    def _parse_program(self, soup: BeautifulSoup, now: datetime) -> list[_ProgramEntry]:
        """Parse the program overview page into entries."""
        entries: list[_ProgramEntry] = []
        for month_block in soup.select(self.SELECTOR_MONTH):
            month_title = month_block.select_one(self.SELECTOR_MONTH_TITLE)
            month_name = month_title.get_text(strip=True) if month_title else ""
            for item in month_block.select(self.SELECTOR_EVENT):
                entry = self._parse_program_event(item, month_name, now)
                if entry:
                    entries.append(entry)
        return entries

    def _parse_program_event(
        self, item: Tag, month_name: str, now: datetime
    ) -> _ProgramEntry | None:
        link = item.find_parent("a", href=True)
        url = str(link.get("href", "")).strip() if link else ""
        if not url:
            return None
        if url.startswith("/"):
            url = f"{self.BASE_URL}{url}"

        day_elem = item.select_one(self.SELECTOR_DAY)
        day_text = day_elem.get_text(" ", strip=True) if day_elem else ""
        day_match = re.search(r"(\d{1,2})", day_text)
        if not day_match:
            return None
        day = parse_day(
            f"{day_match.group(1)} {month_name}", source_key="weltspiele", now=now
        )
        if day is None:
            return None

        title = self._extract_title(item)
        if not title:
            return None

        tag_elem = item.select_one(self.SELECTOR_TAG)
        tag = tag_elem.get_text(strip=True) if tag_elem else None

        lineup = self._extract_lineup(item)

        return _ProgramEntry(
            title=title,
            day=day,
            url=url,
            tag=tag,
            lineup=lineup,
        )

    def _extract_title(self, item: Tag) -> str:
        candidates = item.select(self.SELECTOR_TITLE)
        for candidate in candidates:
            classes = candidate.get("class") or []
            if "underline-rich-text-box" in classes:
                continue
            title = candidate.get_text(strip=True)
            if title:
                return title
        return ""

    def _extract_lineup(self, item: Tag) -> str | None:
        blocks = item.select(self.SELECTOR_LINEUP)
        if not blocks:
            return None
        text = " ".join(block.get_text(" ", strip=True) for block in blocks)
        text = " ".join(text.split())
        return text or None

    def _build_event(self, client, entry: _ProgramEntry, now: datetime) -> Event:
        show_date, page_title, page_ok = self._fetch_event_page(client, entry.url)
        # The event page adds the time: "Sat 27 January 22:00-10:00".
        start = parse_event_start(
            show_date or "", source_key="weltspiele", now=now
        ) or EventStart(entry.day)

        title = page_title or entry.title

        event_url = entry.url if page_ok else self.PROGRAM_URL

        return Event(
            title=title,
            date=start.at,
            venue=self.source_name,
            url=event_url,
            category="radar",
            metadata={
                **start.metadata(),
                "subtitle": entry.lineup[:200] if entry.lineup else "",
                "event_type": entry.tag or "club",
                "address": self.ADDRESS,
            },
        )

    def _fetch_event_page(
        self, client, url: str
    ) -> tuple[str | None, str | None, bool]:
        response = client.get(url)
        page_ok = response.status_code < 400
        if not page_ok:
            logger.debug(
                "Weltspiele event page returned %d: %s", response.status_code, url
            )
        soup = BeautifulSoup(response.text, "html.parser")

        show_date_elem = soup.select_one(self.SELECTOR_SHOW_DATE)
        show_date = show_date_elem.get_text(" ", strip=True) if show_date_elem else None

        title_elem = soup.select_one(self.SELECTOR_EVENT_TITLE)
        title = title_elem.get_text(strip=True) if title_elem else None
        return show_date, title or None, page_ok
