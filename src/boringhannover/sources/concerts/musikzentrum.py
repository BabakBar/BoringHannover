"""MusikZentrum Hannover source using its public calendar REST API.

The API, not the listing page: /veranstaltungen/ shows one calendar month, so
near a month's end it hides gigs that are only days away.
"""

from __future__ import annotations

from typing import Any, ClassVar

from boringhannover.availability import POSTPONED, listing_status
from boringhannover.date_parsing import parse_iso_start
from boringhannover.models import Event
from boringhannover.sanitize import to_plain_text
from boringhannover.sources.base import register_source
from boringhannover.sources.tribe_calendar import TribeCalendarSource


__all__ = ["MusikZentrumSource"]


@register_source("musikzentrum")
class MusikZentrumSource(TribeCalendarSource):
    """Fetch gigs from https://musikzentrum-hannover.de/veranstaltungen/"""

    source_name: ClassVar[str] = "MusikZentrum"
    source_type: ClassVar[str] = "concert"

    API_URL: ClassVar[str] = (
        "https://musikzentrum-hannover.de/wp-json/tribe/events/v1/events"
    )
    ADDRESS: ClassVar[str] = "Emil-Meyer-Str. 26, 30165 Hannover"

    def _parse_event(self, item: dict[str, Any]) -> Event:
        """Parse one gig, raising when it lacks what an event needs."""
        # The venue pastes U+FFFC, an invisible object placeholder, into titles.
        title = to_plain_text(item["title"].replace("\ufffc", ""), 200)
        start = parse_iso_start(item["start_date"])
        if not title or start is None:
            msg = f"gig without a title or readable date: {item['url']}"
            raise ValueError(msg)

        image = item.get("image")
        # A moved gig is listed on its new date, so "postponed" would say the
        # opposite of what the reader needs.
        moved = listing_status(title, None) == POSTPONED
        return Event(
            title=title,
            date=start.at,
            venue=self.source_name,
            url=item["url"],
            category="radar",
            metadata={
                **start.metadata(),
                "image_url": image["url"] if image else "",
                "event_type": "concert",
                "event_type_assumed": True,
                "address": self.ADDRESS,
                **({"status": "rescheduled"} if moved else {}),
            },
        )
