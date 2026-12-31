"""Kulturpalast Linden Hannover source using its public calendar REST API."""

from __future__ import annotations

from typing import Any, ClassVar

from boringhannover.date_parsing import EventStart, parse_iso_start
from boringhannover.models import Event
from boringhannover.sanitize import to_plain_text
from boringhannover.sources.base import register_source
from boringhannover.sources.tribe_calendar import TribeCalendarSource


__all__ = ["KulturpalastLindenSource"]


@register_source("kulturpalast_linden")
class KulturpalastLindenSource(TribeCalendarSource):
    """Fetch the programme from https://kulturpalast-hannover.de/events/"""

    source_name: ClassVar[str] = "Kulturpalast Linden"
    source_type: ClassVar[str] = "concert"

    API_URL: ClassVar[str] = (
        "https://kulturpalast-hannover.de/wp-json/tribe/events/v1/events"
    )
    ADDRESS: ClassVar[str] = "Deisterstraße 24, 30449 Hannover"
    # The venue's own tags for live music. Its plain "Musik" also covers DJ nights.
    CONCERT_TAGS: ClassVar[frozenset[str]] = frozenset({"konzert", "live music"})

    def _parse_event(self, item: dict[str, Any]) -> Event:
        """Parse one event, raising when it lacks what a listing needs."""
        title = to_plain_text(item["title"], 200)
        start = parse_iso_start(item["start_date"])
        if not title or start is None:
            msg = f"event without a title or readable date: {item['url']}"
            raise ValueError(msg)
        if item["all_day"]:
            start = EventStart(start.day)

        tags = {tag["name"].casefold() for tag in item["tags"]}
        return Event(
            title=title,
            date=start.at,
            venue=self.source_name,
            url=item["url"],
            category="radar",
            metadata={
                **start.metadata(),
                "event_type": "concert" if tags & self.CONCERT_TAGS else "event",
                "address": self.ADDRESS,
            },
        )
