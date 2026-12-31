"""MusikZentrum Hannover source using its public calendar REST API.

The API, not the listing page: /veranstaltungen/ shows one calendar month, so
near a month's end it hides gigs that are only days away.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from boringhannover.availability import POSTPONED, listing_status
from boringhannover.constants import EVENT_LOOKAHEAD_DAYS
from boringhannover.date_parsing import parse_iso_start
from boringhannover.models import Event
from boringhannover.sanitize import to_plain_text
from boringhannover.sources.base import BaseSource, create_http_client, register_source


if TYPE_CHECKING:
    from datetime import datetime


__all__ = ["MusikZentrumSource"]

logger = logging.getLogger(__name__)


@register_source("musikzentrum")
class MusikZentrumSource(BaseSource):
    """Fetch gigs from https://musikzentrum-hannover.de/veranstaltungen/"""

    source_name: ClassVar[str] = "MusikZentrum"
    source_type: ClassVar[str] = "concert"

    API_URL: ClassVar[str] = (
        "https://musikzentrum-hannover.de/wp-json/tribe/events/v1/events"
    )
    ADDRESS: ClassVar[str] = "Emil-Meyer-Str. 26, 30165 Hannover"

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch gigs inside the shared aggregation horizon."""
        cutoff = now + timedelta(days=EVENT_LOOKAHEAD_DAYS)
        with create_http_client() as client:
            response = client.get(
                self.API_URL,
                params={
                    "start_date": now.strftime("%Y-%m-%d"),
                    "end_date": cutoff.strftime("%Y-%m-%d"),
                    "per_page": "50",
                },
            )
            response.raise_for_status()
            payload = response.json()

        events = self.parse_items(payload["events"], self._parse_event)
        # One hall cannot fill a page in two weeks; say so if it ever does.
        if payload["total_pages"] > 1:
            self.note_incomplete("calendar has more than one page")
        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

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
