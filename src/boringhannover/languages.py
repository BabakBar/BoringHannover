"""Spoken and subtitle languages of a film showing, as ISO 639-1 codes."""

from __future__ import annotations

import logging
import re
from typing import Final


__all__ = ["LANGUAGE_CODES", "parse_language_label"]

logger = logging.getLogger(__name__)

# German language names, as cinemas write them, to ISO 639-1. The only map: a
# name missing here has no code and is logged, never abbreviated by guesswork.
LANGUAGE_CODES: Final[dict[str, str]] = {
    "afrikaans": "AF",
    "albanisch": "SQ",
    "amharisch": "AM",
    "arabisch": "AR",
    "armenisch": "HY",
    "aserbaidschanisch": "AZ",
    "baskisch": "EU",
    "belarussisch": "BE",
    "bengalisch": "BN",
    "birmanisch": "MY",
    "bosnisch": "BS",
    "bulgarisch": "BG",
    "chinesisch": "ZH",
    "dänisch": "DA",
    "deutsch": "DE",
    "englisch": "EN",
    "estnisch": "ET",
    "farsi": "FA",
    "finnisch": "FI",
    "flämisch": "NL",
    "französisch": "FR",
    "galicisch": "GL",
    "georgisch": "KA",
    "griechisch": "EL",
    "grönländisch": "KL",
    "gujarati": "GU",
    "hebräisch": "HE",
    "hindi": "HI",
    "indonesisch": "ID",
    "irisch": "GA",
    "isländisch": "IS",
    "italienisch": "IT",
    "japanisch": "JA",
    "jiddisch": "YI",
    "kannada": "KN",
    "kantonesisch": "ZH",
    "kasachisch": "KK",
    "katalanisch": "CA",
    "khmer": "KM",
    "kirgisisch": "KY",
    "koreanisch": "KO",
    "kroatisch": "HR",
    "kurdisch": "KU",
    "laotisch": "LO",
    "lateinisch": "LA",
    "lettisch": "LV",
    "litauisch": "LT",
    "luxemburgisch": "LB",
    "malaiisch": "MS",
    "malayalam": "ML",
    "maltesisch": "MT",
    "mandarin": "ZH",
    "maori": "MI",
    "marathi": "MR",
    "mazedonisch": "MK",
    "mongolisch": "MN",
    "nepalesisch": "NE",
    "niederländisch": "NL",
    "norwegisch": "NO",
    "paschtu": "PS",
    "persisch": "FA",
    "polnisch": "PL",
    "portugiesisch": "PT",
    "punjabi": "PA",
    "rumänisch": "RO",
    "russisch": "RU",
    "samisch": "SE",
    "schwedisch": "SV",
    "schweizerdeutsch": "DE",
    "serbisch": "SR",
    "singhalesisch": "SI",
    "slowakisch": "SK",
    "slowenisch": "SL",
    "somali": "SO",
    "spanisch": "ES",
    "suaheli": "SW",
    "tagalog": "TL",
    "tamil": "TA",
    "telugu": "TE",
    "thailändisch": "TH",
    "tibetisch": "BO",
    "tschechisch": "CS",
    "türkisch": "TR",
    "ukrainisch": "UK",
    "ungarisch": "HU",
    "urdu": "UR",
    "usbekisch": "UZ",
    "vietnamesisch": "VI",
    "walisisch": "CY",
    "wolof": "WO",
    "zulu": "ZU",
}


def parse_language_label(label: str) -> tuple[str | None, str | None]:
    """Return the spoken and subtitle codes a cinema's label states.

    Labels read "Sprache: Englisch, Untertitel: Deutsch"; either part may be
    missing and is then None. Of several languages the first is returned.
    """
    return _code(label, "Sprache"), _code(label, "Untertitel")


def _code(label: str, field: str) -> str | None:
    match = re.search(rf"\b{field}:\s*([^\W\d_]+)", label)
    if match is None:
        return None
    code = LANGUAGE_CODES.get(match[1].casefold())
    if code is None:
        logger.warning("No ISO 639-1 code for %s %r", field, match[1])
    return code
