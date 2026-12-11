"""Print the newest stable release that has been public for at least a week.

Reads a GitHub releases list (JSON) on stdin; the argument is the tag prefix to
strip (``bun-v``, ``v`` or empty). Runtime pins get the same seven-day hold as
the lockfiles (#142): compromised releases are usually pulled within days, and
patch moves merge without review.
"""

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from typing import TypedDict


MIN_AGE = timedelta(days=7)


class Release(TypedDict):
    tag_name: str
    draft: bool
    prerelease: bool
    published_at: str | None


def settled_release(releases: list[Release], prefix: str, now: datetime) -> str:
    versions = []
    for release in releases:
        published = release["published_at"]
        version = release["tag_name"].removeprefix(prefix)
        if (
            release["draft"]
            or release["prerelease"]
            or published is None
            or now - datetime.fromisoformat(published) < MIN_AGE
            or not re.fullmatch(r"\d+\.\d+\.\d+", version)
        ):
            continue
        versions.append(tuple(map(int, version.split("."))))
    if not versions:
        raise SystemExit("No stable release has been public for a week")
    return ".".join(map(str, max(versions)))


if __name__ == "__main__":
    print(settled_release(json.load(sys.stdin), sys.argv[1], datetime.now(UTC)))
