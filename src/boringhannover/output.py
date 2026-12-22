"""Write one run's output: the web snapshot and the weekly archive."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

from boringhannover.constants import BERLIN_TZ
from boringhannover.exporters import archive_weekly_data, export_web_json


if TYPE_CHECKING:
    from boringhannover.models import Event
    from boringhannover.occasions import OccasionDefinition
    from boringhannover.source_outcomes import SourceOutcome

__all__ = ["EventsData", "export_run", "record_source_outcomes"]

logger = logging.getLogger(__name__)


class EventsData(TypedDict):
    """Categorized events from one scrape, and what each source operation did."""

    movies_this_week: list[Event]
    big_events_radar: list[Event]
    city_occasions: NotRequired[list[OccasionDefinition]]
    source_outcomes: list[SourceOutcome]


def export_run(
    events_data: EventsData,
    output_dir: str | Path = "output",
    *,
    now: datetime | None = None,
) -> None:
    """Write web_events.json, the occasion programmes and the weekly archive."""
    current = (now or datetime.now(BERLIN_TZ)).astimezone(BERLIN_TZ)
    # The ISO year labels the week and names the archive; see export_web_json
    # for the calendar year dates are displayed against.
    year, week, _ = current.isocalendar()
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    movies = events_data["movies_this_week"]
    concerts = events_data["big_events_radar"]
    occasions = events_data.get("city_occasions", [])

    export_web_json(
        movies,
        concerts,
        output_path,
        week,
        year,
        occasion_definitions=occasions,
        generated_at=current,
    )
    archive_weekly_data(
        movies,
        concerts,
        output_path,
        week,
        year,
        occasion_definitions=occasions,
        source_outcomes=events_data["source_outcomes"],
        now=current,
    )
    logger.info(
        "Exported %d movies, %d concerts and %d occasions to %s",
        len(movies),
        len(concerts),
        len(occasions),
        output_path,
    )


def record_source_outcomes(
    events_data: EventsData,
    output_dir: str | Path = "output",
    *,
    now: datetime,
) -> None:
    """Append this run's source outcomes as one line of the run history.

    The weekly archive is replaced by each run and only accepted runs are
    backed up, so a refused run's counts would otherwise be lost. One line
    per run lets an adapter be compared with its own earlier runs.
    """
    line = {
        "run": now.astimezone(BERLIN_TZ).isoformat(),
        "outcomes": [asdict(outcome) for outcome in events_data["source_outcomes"]],
    }
    with (Path(output_dir) / "source-outcomes.jsonl").open(
        "a", encoding="utf-8"
    ) as log:
        log.write(json.dumps(line, ensure_ascii=False) + "\n")
