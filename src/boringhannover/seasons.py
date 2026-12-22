"""Dated editions of the seasonal occasions, read from ``data/seasons.toml``."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import date
from importlib.resources import files


__all__ = ["Season", "load_seasons"]


@dataclass(frozen=True, slots=True)
class Season:
    """One edition with published dates; ``evidence`` is the page stating them."""

    id: str
    start: date
    end: date
    daily: bool
    evidence: str

    def __post_init__(self) -> None:
        """Reject an edition whose dates have no source."""
        # datetime is a date too, but a TOML edition has no time of day.
        if type(self.start) is not date or type(self.end) is not date:
            msg = f"Season {self.id!r} needs plain start and end dates"
            raise ValueError(msg)
        if self.start > self.end:
            msg = f"Season {self.id!r} starts after it ends"
            raise ValueError(msg)
        if not self.evidence.startswith("https://"):
            msg = f"Season {self.id!r} needs the HTTPS page that states its dates"
            raise ValueError(msg)


def load_seasons(name: str) -> tuple[Season, ...]:
    """Return every edition of one seasonal occasion, oldest first."""
    raw = files("boringhannover").joinpath("data/seasons.toml").read_bytes()
    editions = tomllib.loads(raw.decode("utf-8"))[name]
    return tuple(sorted((Season(**item) for item in editions), key=lambda s: s.start))
