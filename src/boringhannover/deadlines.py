"""When a published occasion closes, ends and expires.

This is the only place that turns an occasion's Berlin dates into instants. The
export stores them on each record as ``deadlines``; the Astro build, the
browser and nginx compare a clock with those numbers and derive no dates.

All values are Unix milliseconds:

- ``closesAt``: the last confirmed appointment is over. Without an end time for
  every appointment on the final date it equals ``endedAt``.
- ``endedAt``: the Berlin midnight after the inclusive end date. From here on
  the page is retained but no longer listed or indexed.
- ``expiresAt``: the Berlin midnight after the retained dates; then 404.
- ``calendar``: for each date with a calendar file, when that file expires.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, time, timedelta

from boringhannover.constants import BERLIN_TZ, OCCASION_RETENTION_DAYS
from boringhannover.snapshot import Record, as_date, as_rows


__all__ = ["ended_at", "expires_at", "occasion_deadlines"]


def _midnight_after(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(), BERLIN_TZ)


def ended_at(end: date) -> datetime:
    """Return the instant an inclusive end date is over in Berlin."""
    return _midnight_after(end)


def expires_at(end: date) -> datetime:
    """Return the instant the retained page of an ended occasion disappears."""
    return _midnight_after(end + timedelta(days=OCCASION_RETENTION_DAYS))


def _instants(day: date, wall: object) -> list[datetime]:
    """Return every instant a Berlin wall time names: none in the spring gap,
    two in the repeated autumn hour."""
    if wall == "24:00":
        return [_midnight_after(day)]
    local = datetime.combine(day, time.fromisoformat(str(wall)), BERLIN_TZ)
    instants = {local.replace(fold=fold).astimezone(UTC) for fold in (0, 1)}
    return sorted(
        instant
        for instant in instants
        if instant.astimezone(BERLIN_TZ).replace(tzinfo=None)
        == local.replace(tzinfo=None)
    )


def _milliseconds(instant: datetime) -> int:
    return int(instant.timestamp()) * 1000


def _ends_after_start(row: Record) -> bool:
    """An end at or before the start (20:00-02:00) does not say which day it means."""
    start, end = row.get("startTime"), row.get("endTime")
    return end is not None and (start is None or str(end) > str(start))


def _closes_at(rows: list[Record], end: date) -> datetime:
    final = [row for row in rows if as_date(row["date"]) == end]
    if not final or not all(_ends_after_start(row) for row in final):
        return ended_at(end)
    # In the repeated hour the later instant is the one that is surely over.
    ends = [_instants(end, row["endTime"]) for row in final]
    if not all(ends):
        return ended_at(end)
    return max(instants[-1] for instants in ends)


def _calendar(rows: list[Record]) -> dict[str, int]:
    """Only dates whose times name one instant get a file; never expand a season."""
    dates = Counter(as_date(row["date"]) for row in rows)
    result: dict[str, int] = {}
    for row in rows:
        day = as_date(row["date"])
        if dates[day] != 1:
            continue
        starts = _instants(day, row["startTime"]) if row.get("startTime") else []
        ends = _instants(day, row["endTime"]) if row.get("endTime") else []
        if row.get("startTime") and len(starts) != 1:
            continue
        if row.get("endTime") and (
            len(starts) != 1 or len(ends) != 1 or ends[0] <= starts[0]
        ):
            continue
        result[day.isoformat()] = _milliseconds(ends[0] if ends else ended_at(day))
    return result


def occasion_deadlines(summary: Record) -> Record:
    """Return the deadlines of one exported occasion record."""
    end = as_date(summary["endDate"])
    confidence = summary.get("scheduleConfidence")
    # Occurrences are confirmed appointments only in a parsed schedule.
    confirmed = (
        as_rows(summary.get("occurrences", []))
        if confidence in ("continuous", "discrete")
        else []
    )
    dated: list[Record] = confirmed
    if (
        not dated
        and confidence != "discrete"
        and summary["startDate"] == end.isoformat()
    ):
        dated = [{"date": end.isoformat()}]
    if summary.get("sourceStatus") in ("cancelled", "postponed"):
        dated = []
    return {
        "closesAt": _milliseconds(_closes_at(confirmed, end)),
        "endedAt": _milliseconds(ended_at(end)),
        "expiresAt": _milliseconds(expires_at(end)),
        "calendar": _calendar(dated),
    }
