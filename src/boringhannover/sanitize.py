"""Normalise scraped text and URLs before they are exported.

``to_plain_text`` is not a security boundary: its result is plain text and may
contain a literal ``<``. Each output escapes for its own format instead: Astro
text and attributes, JSON-LD, SVG, ICS, sitemap XML, and the SSI that nginx runs
over the built pages (web/src/utils/ssi.ts). ``sanitize_url`` is a boundary: it
lets only http(s) URLs through.
"""

from __future__ import annotations

import html
import re
from typing import Final

import nh3


__all__ = [
    "MAX_DESCRIPTION_LENGTH",
    "MAX_TITLE_LENGTH",
    "MAX_URL_LENGTH",
    "MAX_VENUE_LENGTH",
    "sanitize_url",
    "to_plain_text",
    "truncate_text",
]

# U+00AD: an invisible hyphenation hint. hannover.de puts it inside titles,
# where it breaks copy-paste and search (#60).
_SOFT_HYPHEN: Final[str] = "\u00ad"

# The one definition of each length limit. Event refuses anything longer, as a
# sign of a scraper reading the wrong element; the export shortens to fit.
MAX_TITLE_LENGTH: Final[int] = 200
MAX_VENUE_LENGTH: Final[int] = 100
MAX_URL_LENGTH: Final[int] = 500
MAX_DESCRIPTION_LENGTH: Final[int] = 1000


def to_plain_text(text: str | None, max_length: int = 500) -> str:
    """Turn an HTML fragment into one line of plain text, shortened to fit.

    Tags are dropped, then entities are decoded, so text that was encoded in
    the source comes back as the characters it stands for. The result can
    therefore look like markup and must be escaped wherever it is written.

    Args:
        text: Raw text that may contain HTML.
        max_length: Maximum allowed length (default 500).

    Returns:
        Plain text, or an empty string if the input is None or empty.

    Example:
        >>> to_plain_text("<b>Rock</b> &amp; Pop")
        'Rock & Pop'
        >>> to_plain_text("&lt;b&gt; is a tag")
        '<b> is a tag'
        >>> to_plain_text("<script>alert('xss')</script>Hello")
        'Hello'
        >>> to_plain_text("one two three", max_length=10)
        'one two…'
    """
    if not text:
        return ""

    # An empty tag set drops every tag, and script and style with their content.
    cleaned = nh3.clean(text, tags=set())

    # Decode HTML entities (e.g., &amp; -> &, &shy; -> U+00AD)
    cleaned = html.unescape(cleaned).replace(_SOFT_HYPHEN, "")

    # Normalize whitespace (collapse multiple spaces/newlines)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    return truncate_text(cleaned, max_length)


def truncate_text(text: str, max_length: int) -> str:
    """Shorten text to ``max_length`` characters without cutting a word in half.

    Cuts at the last space when one exists in the second half of the allowed
    length, otherwise falls back to a hard cut (e.g. one very long word).
    A single ``…`` marks every shortened result; untouched text gets none.

    Example:
        >>> truncate_text("Die Tour feiert das neue Album", 20)
        'Die Tour feiert das…'
    """
    if len(text) <= max_length:
        return text

    cut = text[: max_length - 1]
    # The cut already ends a word when the next character is not part of it.
    if text[max_length - 1].isalnum():
        last_space = cut.rfind(" ")
        if last_space >= max_length // 2:
            cut = cut[:last_space]
    return cut.rstrip(" ,;:.-\u2013\u2014") + "…"


def sanitize_url(url: str | None) -> str:
    """Validate and sanitize URL to prevent injection attacks.

    Only http:// and https:// pass; javascript:, data: and every other
    scheme are rejected.

    Args:
        url: URL string to validate.

    Returns:
        Validated URL, or empty string if invalid/dangerous.

    Example:
        >>> sanitize_url("https://example.com/event")
        'https://example.com/event'
        >>> sanitize_url("javascript:alert('xss')")
        ''
        >>> sanitize_url("data:text/html,<script>...")
        ''
    """
    if not url:
        return ""

    url = url.strip()

    # Reject URLs that are too long (potential DoS)
    if len(url) > MAX_URL_LENGTH:
        return ""

    if not url.lower().startswith(("http://", "https://")):
        return ""

    return url
