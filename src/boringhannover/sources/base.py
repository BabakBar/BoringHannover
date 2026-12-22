"""Base classes and registry for BoringHannover event sources.

This module provides:
- BaseSource: Abstract base class for all event sources
- @register_source: Decorator for automatic source registration
- Registry function: get_all_sources

Example:
    @register_source("my_venue")
    class MyVenueSource(BaseSource):
        source_name = "My Venue"
        source_type = "concert"

        def fetch(self, *, now: datetime) -> list[Event]:
            ...
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import replace
from typing import TYPE_CHECKING, ClassVar, TypeVar


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from datetime import datetime

import httpx

from boringhannover.config import (
    MAX_REMOTE_PAGES,
    REQUEST_TIMEOUT_SECONDS,
    USER_AGENT,
)
from boringhannover.source_outcomes import ItemCounts, describe_error


if TYPE_CHECKING:
    from boringhannover.models import Event
    from boringhannover.occasions import OccasionDefinition

__all__ = [
    "BaseSource",
    "create_http_client",
    "get_all_sources",
    "is_original_version",
    "register_source",
    "unregister_module",
]

logger = logging.getLogger(__name__)


_REGISTRY: dict[str, type[BaseSource]] = {}

T = TypeVar("T", bound="BaseSource")
Item = TypeVar("Item")


def register_source(name: str) -> Callable[[type[T]], type[T]]:
    """Decorator to register a source in the global registry.

    Args:
        name: Unique identifier for the source (e.g., "astor_hannover").

    Returns:
        Decorator function that registers the class.

    Raises:
        ValueError: If the name is taken. While sources are discovered this
            fails the second module's import, which is recorded as a failed
            outcome, and the first registration stays.

    Example:
        @register_source("my_cinema")
        class MyCinemaSource(BaseSource):
            ...
    """

    def decorator(cls: type[T]) -> type[T]:
        if (existing := _REGISTRY.get(name)) is not None:
            msg = (
                f"Source {name!r} is already registered by "
                f"{existing.__module__}.{existing.__qualname__}"
            )
            raise ValueError(msg)
        _REGISTRY[name] = cls
        logger.debug("Registered source: %s -> %s", name, cls.__name__)
        return cls

    return decorator


def get_all_sources() -> dict[str, type[BaseSource]]:
    """Get all registered sources.

    Returns:
        Dictionary mapping source names to source classes.
    """
    return _REGISTRY.copy()


def unregister_module(module: str) -> list[str]:
    """Remove every source a module registered, and return their names.

    @register_source runs while the module body executes, so a module that
    raises after a class definition has already registered it. Nothing from a
    module that failed to import may run.
    """
    names = [name for name, cls in _REGISTRY.items() if cls.__module__ == module]
    for name in names:
        del _REGISTRY[name]
    return names


class BaseSource(ABC):
    """Abstract base class for all event sources.

    Subclasses must implement:
    - source_name: Human-readable name (e.g., "Astor Grand Cinema")
    - source_type: Category (e.g., "cinema", "concert", "theater")
    - fetch(): Method to retrieve events

    Optional overrides:
    - enabled: Whether the source is active (default: True)
    - max_events: Maximum events to fetch (default: None = unlimited)

    Class Attributes:
        source_name: Human-readable source name.
        source_type: Source category for grouping.
        enabled: Whether this source is active.
        max_events: Optional limit on events to fetch.
    """

    # Subclasses must define these
    source_name: ClassVar[str]
    source_type: ClassVar[str]

    # Optional configuration
    enabled: ClassVar[bool] = True
    max_events: ClassVar[int | None] = None
    occasion: ClassVar[OccasionDefinition | None] = None
    # Set on the instance by parse_items; None means the adapter does not count.
    items: ItemCounts | None = None

    @abstractmethod
    def fetch(self, *, now: datetime) -> list[Event]:
        """Fetch events from this source.

        Args:
            now: The run's clock. Sources never read their own, so every
                "today" and every inferred year agrees within a run.

        Returns:
            List of Event objects from this source.

        Raises:
            httpx.RequestError: If the HTTP request fails.
        """

    def parse_items(
        self, candidates: Iterable[Item], parse: Callable[[Item], Event | None]
    ) -> list[Event]:
        """Parse candidates one at a time, so one bad row never costs the rest.

        ``parse`` returns None to exclude a candidate on purpose and raises
        when it is malformed. Both are counted in ``self.items`` across calls.
        """
        counts = self.items or ItemCounts()
        events: list[Event] = []
        seen = excluded = malformed = 0
        first_error = counts.first_error
        for candidate in candidates:
            seen += 1
            try:
                event = parse(candidate)
            except Exception as exc:
                malformed += 1
                first_error = first_error or describe_error(exc)
                logger.debug("%s: malformed item: %s", self.source_name, exc)
                continue
            if event is None:
                excluded += 1
            else:
                events.append(event)
        self.items = replace(
            counts,
            candidates=counts.candidates + seen,
            excluded=counts.excluded + excluded,
            malformed=counts.malformed + malformed,
            first_error=first_error,
        )
        return events

    def note_incomplete(self, reason: str) -> None:
        """Record that some candidates were never seen, such as a failed page."""
        counts = self.items or ItemCounts()
        self.items = replace(
            counts, incomplete="; ".join(filter(None, [counts.incomplete, reason]))
        )

    def may_read_page(self, page: int, listing: str) -> bool:
        """Whether ``page`` (from 1) is within the paging limit.

        The number of pages is the remote site's claim. Reaching the limit
        makes the fetch partial, because later pages were never seen.
        """
        if page <= MAX_REMOTE_PAGES:
            return True
        self.note_incomplete(f"{listing} stopped at the {MAX_REMOTE_PAGES} page limit")
        return False

    def discover_occasions(self, *, now: datetime) -> list[OccasionDefinition]:
        """Return source-owned occasion summaries, if this source has one.

        Args:
            now: The run's clock, as for fetch.

        An override observes a source instead, so its result is recorded as
        an outcome: it must return the complete inventory, or raise
        IncompleteDiscoveryError with the part it read.
        """
        return [self.occasion] if self.occasion is not None else []

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}(name={self.source_name!r}, type={self.source_type!r})>"


def create_http_client(*, user_agent: str = USER_AGENT) -> httpx.Client:
    """Create a configured HTTP client with standard headers.

    Args:
        user_agent: Overrides the shared User-Agent for one source's client.

    Returns:
        Configured httpx.Client instance.
    """
    return httpx.Client(
        headers={"User-Agent": user_agent},
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    )


def is_original_version(language: str) -> bool:
    """Determine if a movie showing is in original version (OV).

    OV movies are those NOT dubbed in German, including:
    - Movies in English, Japanese, Italian, Spanish, Russian, etc.
    - Movies with German subtitles (indicated by "Untertitel:")

    NOT OV:
    - Movies with "Sprache: Deutsch" without subtitles (German dubs)

    Args:
        language: Language string from the API (e.g., "Sprache: Englisch").

    Returns:
        True if this is an original version showing.
    """
    if not language:
        return False

    # German language is only OV if it has subtitles (foreign film with German subs)
    if "Deutsch" in language:
        return "Untertitel:" in language

    # All other languages are original versions
    return True
