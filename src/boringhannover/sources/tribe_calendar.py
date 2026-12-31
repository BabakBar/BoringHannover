"""Venues that publish their programme with The Events Calendar for WordPress."""

from __future__ import annotations

import logging
from abc import abstractmethod
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from boringhannover.constants import EVENT_LOOKAHEAD_DAYS
from boringhannover.sources.base import BaseSource, create_http_client


if TYPE_CHECKING:
    from datetime import datetime

    from boringhannover.models import Event


__all__ = ["TribeCalendarSource"]

logger = logging.getLogger(__name__)


class TribeCalendarSource(BaseSource):
    """Read the plugin's public REST API for the shared aggregation horizon."""

    API_URL: ClassVar[str]

    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch every event the venue lists inside the horizon."""
        # The API leaves out events on its end date; the horizon includes that day.
        end = now + timedelta(days=EVENT_LOOKAHEAD_DAYS + 1)
        with create_http_client() as client:
            response = client.get(
                self.API_URL,
                params={
                    "start_date": now.strftime("%Y-%m-%d"),
                    "end_date": end.strftime("%Y-%m-%d"),
                    "per_page": "50",
                },
            )
            response.raise_for_status()
            payload = response.json()

        events = self.parse_items(payload["events"], self._parse_event)
        # One venue cannot fill a page in two weeks; say so if it ever does.
        if payload["total_pages"] > 1:
            self.note_incomplete("calendar has more than one page")
        logger.info("Found %d events from %s", len(events), self.source_name)
        return events

    @abstractmethod
    def _parse_event(self, item: dict[str, Any]) -> Event:
        """Parse one event, raising when it lacks what a listing needs."""
