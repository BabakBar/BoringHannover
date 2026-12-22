"""Whole-word keyword matching for the text-based category rules."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["keyword_pattern"]


def keyword_pattern(keywords: Iterable[str]) -> re.Pattern[str]:
    """Compile casefolded keywords into one pattern matching whole words.

    German builds compounds, so a keyword opts in to them with ``*``:
    "bastel*" matches "Bastelabend", "*party" matches "Silvesterparty". A
    plain "sport" matches neither "Transport" nor "Sportfreunde".
    """
    return re.compile(
        "|".join(
            ("" if keyword.startswith("*") else r"(?<!\w)")
            + re.escape(keyword.strip("*"))
            + ("" if keyword.endswith("*") else r"(?!\w)")
            for keyword in keywords
        )
    )
