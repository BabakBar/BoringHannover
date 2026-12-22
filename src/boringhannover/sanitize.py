"""Text sanitization for untrusted scraped content.

This module provides security functions to sanitize data from external sources
before it flows to the frontend. Uses nh3 (Rust-based Ammonia bindings) for
HTML sanitization - NOT bleach (deprecated January 2023).

Usage:
    from boringhannover.sanitize import sanitize_text, sanitize_url

    title = sanitize_text(scraped_title)
    url = sanitize_url(scraped_url)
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
    "sanitize_text",
    "sanitize_url",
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


def sanitize_text(text: str | None, max_length: int = 500) -> str:
    """Remove all HTML tags and limit length.

    Uses nh3 (Rust-based) for fast, safe HTML stripping.
    All HTML tags are removed - no allowlist.

    Args:
        text: Raw text that may contain HTML.
        max_length: Maximum allowed length (default 500).

    Returns:
        Sanitized plain text, or empty string if input is None/empty.

    Example:
        >>> sanitize_text("<script>alert('xss')</script>Hello")
        'Hello'
        >>> sanitize_text("one two three", max_length=10)
        'one two…'
    """
    if not text:
        return ""

    # nh3.clean with empty tags set strips ALL HTML
    # This is safer than trying to maintain an allowlist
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

    Only allows http:// and https:// schemes. Blocks javascript:,
    data:, vbscript:, and other dangerous protocols.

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

    # Normalize for comparison (case-insensitive protocol check)
    url_lower = url.lower()

    # Block dangerous protocols
    dangerous_protocols = (
        "javascript:",
        "data:",
        "vbscript:",
        "file:",
        "about:",
        "blob:",
    )
    if any(url_lower.startswith(proto) for proto in dangerous_protocols):
        return ""

    # Only allow http/https
    if not url_lower.startswith(("http://", "https://")):
        return ""

    return url
