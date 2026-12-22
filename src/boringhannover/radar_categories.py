"""Broad, user-facing categories for the mixed Events Radar."""

from __future__ import annotations

import re
from typing import Final, Literal

from boringhannover.keywords import keyword_pattern


__all__ = [
    "RADAR_CATEGORIES",
    "RadarCategory",
    "classify_radar_category",
]

RadarCategory = Literal[
    "Live Music",
    "Party",
    "Culture & Community",
    "Workshop",
    "Sport",
    "Market",
    "Film",
    "Food & Drink",
]

RADAR_CATEGORIES: Final[tuple[RadarCategory, ...]] = (
    "Live Music",
    "Party",
    "Culture & Community",
    "Workshop",
    "Sport",
    "Market",
    "Film",
    "Food & Drink",
)

# What a source type says about its row. Types such as "event", "show" or
# "quiz" name no Radar category and leave the row to its text.
_TYPE_CATEGORIES: Final[dict[str, RadarCategory]] = {
    "concert": "Live Music",
    "konzert": "Live Music",
    "live_music": "Live Music",
    "party": "Party",
    "sport": "Sport",
}

# Whole words; ``*`` admits German compounds (see keyword_pattern).
_TEXT_RULES: Final[tuple[tuple[RadarCategory, re.Pattern[str]], ...]] = (
    (
        "Sport",
        keyword_pattern(
            (
                "finals 2026 hannover",
                "kickbox*",
                "krökel*",
                "sport",
                "training",
                "*turnier*",
                "yoga*",
            )
        ),
    ),
    ("Film", keyword_pattern(("film screening", "*kino"))),
    ("Market", keyword_pattern(("*flohmarkt*", "stecklingsverkauf"))),
    (
        "Workshop",
        keyword_pattern(
            (
                "bastel*",
                "sommercamp",
                "schreibtreff",
                "wildes schreiben",
                "*workshop*",
            )
        ),
    ),
    ("Food & Drink", keyword_pattern(("bierausschank", "cafe", "café", "ka'fe"))),
    (
        "Culture & Community",
        keyword_pattern(
            (
                "community",
                "connect & growth",
                "mitmachen",
                "offener treff",
                "*plenum",
                "*rundgang",
            )
        ),
    ),
)

_PARTY_MARKERS: Final[re.Pattern[str]] = keyword_pattern(
    ("club night", "*disco", "*party", "*partys", "social dance")
)

_LIVE_MUSIC_MARKERS: Final[re.Pattern[str]] = keyword_pattern(
    ("jazz session", "*konzert*", "live music", "live musik", "music session")
)
# Descriptions call any event "live", so the bare word only counts in a title.
_LIVE_TITLE: Final[re.Pattern[str]] = keyword_pattern(("live",))


def classify_radar_category(
    title: str,
    *,
    description: str = "",
    event_type: str = "",
    genre: str = "",
    type_assumed: bool = False,
) -> RadarCategory:
    """Classify an event by its source's type, else by conservative text markers.

    A type the source states decides first. ``type_assumed`` marks one the
    adapter filled in for a whole mixed programme (a workshop at Pavillon is
    typed "concert" too); it only decides when the text says nothing.
    """
    typed = _TYPE_CATEGORIES.get(event_type.casefold().strip())
    if typed and not type_assumed:
        return typed

    name = title.casefold().replace("\N{RIGHT SINGLE QUOTATION MARK}", "'")
    details = description.casefold().replace("\N{RIGHT SINGLE QUOTATION MARK}", "'")
    searchable = f"{name} {details}"
    for category, pattern in _TEXT_RULES:
        if pattern.search(searchable):
            return category
    if _PARTY_MARKERS.search(searchable):
        return "Party"
    if typed:
        return typed
    if genre or _LIVE_MUSIC_MARKERS.search(searchable) or _LIVE_TITLE.search(name):
        return "Live Music"
    return "Culture & Community"
