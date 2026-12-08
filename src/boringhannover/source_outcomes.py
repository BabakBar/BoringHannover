"""What each source operation in one run actually produced.

A count alone cannot tell a legitimately empty result from a failed or
partial one, so aggregation records one outcome per fetch and per occasion
discovery. The outcomes decide whether the run may replace the public site.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal


if TYPE_CHECKING:
    from collections.abc import Collection

    from boringhannover.occasions import OccasionDefinition
    from boringhannover.output import EventsData

__all__ = [
    "CRITICAL_DISCOVERY",
    "MALFORMED_SHARE",
    "IncompleteDiscoveryError",
    "ItemCounts",
    "SourceOutcome",
    "describe_error",
    "publication_refusal",
]

Operation = Literal["import", "fetch", "discover_occasions"]
State = Literal["success", "empty", "partial", "failed", "disabled"]
Completion = Literal["complete", "incomplete", "unknown"]

_MAX_REASON_LENGTH = 200
# A fetch whose malformed items reach this share of its candidates is partial:
# one odd card is noise, a tenth of the listing is a parser out of step.
MALFORMED_SHARE: Final[float] = 0.1

logger = logging.getLogger(__name__)

# Occasion discovery every production publication must observe. It is declared
# here, apart from the source modules, so a module that fails to import or
# register cannot take its own expectation with it. To stop running one of
# these on purpose, set ``enabled = False`` on the source: the run then records
# a "disabled" outcome instead of silently missing it.
CRITICAL_DISCOVERY: Final[frozenset[str]] = frozenset(
    {
        "hannover_festival_calendar",
        "hannover_christmas_calendar",
    }
)


class IncompleteDiscoveryError(Exception):
    """Occasion discovery stopped short but kept every occasion it read."""

    def __init__(self, occasions: list[OccasionDefinition], reason: str) -> None:
        super().__init__(reason)
        self.occasions = occasions
        self.reason = reason


def describe_error(exc: BaseException) -> str:
    """Return an exception's type and first line, short enough for one log line."""
    lines = str(exc).strip().splitlines()
    text = f"{type(exc).__name__}: {lines[0]}" if lines else type(exc).__name__
    return text[:_MAX_REASON_LENGTH]


@dataclass(frozen=True, slots=True)
class ItemCounts:
    """What one fetch saw, item by item.

    Every candidate the adapter recognised is either valid, excluded on
    purpose (a dubbed film, a German-only play) or malformed (unparseable or
    rejected by Event validation). ``incomplete`` says why some candidates
    were never seen, such as a listing page that failed.
    """

    candidates: int = 0
    excluded: int = 0
    malformed: int = 0
    first_error: str = ""
    incomplete: str = ""

    @property
    def valid(self) -> int:
        return self.candidates - self.excluded - self.malformed

    def shortfall(self) -> str:
        """Why this fetch is partial, or "" if its items are trustworthy."""
        if self.incomplete:
            return self.incomplete
        if self.malformed and self.malformed >= MALFORMED_SHARE * self.candidates:
            return (
                f"{self.malformed} of {self.candidates} items malformed, "
                f"first: {self.first_error}"
            )
        return ""

    def __str__(self) -> str:
        return (
            f"{self.candidates} candidates: {self.valid} valid, "
            f"{self.excluded} excluded, {self.malformed} malformed"
        )


@dataclass(frozen=True, slots=True)
class SourceOutcome:
    """One source operation's result in one run.

    ``count`` is the number of usable items the operation produced, kept
    even when it stopped early. ``completion`` is only "complete" when the
    operation itself confirmed it read the whole source; a fetch adapter
    cannot, so its zero is never proof of an empty source. ``items`` holds
    the per-item counts of a fetch whose adapter reports them.
    """

    source: str
    operation: Operation
    state: State
    count: int
    completion: Completion
    reason: str = ""
    items: ItemCounts | None = None

    @classmethod
    def finished(
        cls,
        source: str,
        operation: Operation,
        count: int,
        *,
        completion: Completion,
        items: ItemCounts | None = None,
    ) -> SourceOutcome:
        """Record an operation that returned normally."""
        return cls(
            source,
            operation,
            "success" if count else "empty",
            count,
            completion,
            items=items,
        )

    @classmethod
    def partial(
        cls,
        source: str,
        operation: Operation,
        count: int,
        reason: str,
        items: ItemCounts | None = None,
    ) -> SourceOutcome:
        """Record an operation that kept ``count`` items but stopped short."""
        return cls(source, operation, "partial", count, "incomplete", reason, items)

    @classmethod
    def failed(
        cls,
        source: str,
        operation: Operation,
        exc: BaseException,
    ) -> SourceOutcome:
        """Record an operation that produced nothing usable."""
        return cls(source, operation, "failed", 0, "incomplete", describe_error(exc))

    @classmethod
    def disabled(cls, source: str, operation: Operation) -> SourceOutcome:
        """Record an operation intentionally switched off in code."""
        return cls(source, operation, "disabled", 0, "unknown", "enabled = False")

    def __str__(self) -> str:
        text = (
            f"{self.source} {self.operation}: {self.state}, "
            f"{self.count} usable, completion {self.completion}"
        )
        if self.items is not None:
            text += f"; {self.items}"
        return f"{text} ({self.reason})" if self.reason else text


def publication_refusal(
    events_data: EventsData,
    *,
    expected_discovery: Collection[str] | None = None,
) -> str | None:
    """Return why this run must not replace the public site, or None if it may.

    Every publication replaces the whole public inventory. Carry-forward
    protects known occasions omitted by a complete discovery, but does not
    establish that an incomplete discovery is safe to publish. So:

    - Occasion discovery is critical. An occasion missing from a failed or
      partial discovery leaves an unverified inventory gap. Only a complete
      discovery may be published, including a complete empty one reconciled
      against validated prior publication.
    - Critical discovery must be observed. An expected discovery with no
      outcome at all (its module failed to import, or it never registered)
      is refused like a failed one. One switched off with ``enabled = False``
      records a "disabled" outcome and is allowed, with a warning.
    - Fetches stay isolated: a failed venue costs only its own events. But a
      replacement without any movie or Radar event would empty the site on no
      evidence, since no fetch can confirm it read a complete source. What
      counts is what would be published: rows a source returned may all lie
      outside the window, so fetch counts serve only as diagnosis.
    """
    outcomes = events_data["source_outcomes"]
    expected = CRITICAL_DISCOVERY if expected_discovery is None else expected_discovery
    discovery = {o.source: o for o in outcomes if o.operation == "discover_occasions"}
    missing = sorted(set(expected) - discovery.keys())
    if missing:
        imports = [str(o) for o in outcomes if o.operation == "import"]
        return (
            "missing critical occasion discovery: "
            + ", ".join(missing)
            + (" (" + "; ".join(imports) + ")" if imports else "")
        )
    for outcome in discovery.values():
        if outcome.state == "disabled" and outcome.source in expected:
            logger.warning(
                "Critical occasion discovery %s is disabled; publishing without it",
                outcome.source,
            )
    unsafe = [
        outcome
        for outcome in outcomes
        if outcome.operation == "discover_occasions"
        and outcome.state != "disabled"
        and outcome.completion != "complete"
    ]
    if unsafe:
        return "incomplete occasion discovery: " + "; ".join(map(str, unsafe))

    if not events_data["movies_this_week"] and not events_data["big_events_radar"]:
        failed = [
            str(outcome)
            for outcome in outcomes
            if outcome.operation == "fetch" and outcome.state == "failed"
        ]
        return "no events to publish" + (": " + "; ".join(failed) if failed else "")
    return None
