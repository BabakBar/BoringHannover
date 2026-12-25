"""Check from outside the server that the scraper runs and the site is current.

Compares three independent facts:

- the scraper's run receipt (src/boringhannover/run_receipt.py),
- the data committed on master, which is this checkout,
- the data revision that the public homepage serves.

A failed workflow run is the alert: GitHub notifies its owner, and every later
check fails again until the cause is gone. Prints one line per finding and exits
non-zero for an error. Standard library only, like rollout.py.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import URLError

from public_data import DATA_ROOT, data_revision
from rollout import get_text, scraper_receipt


# The scraper's schedule in Coolify, in UTC: (weekday, hour), Monday is 0.
SCHEDULE = ((1, 9), (4, 9), (6, 18))
# How late a run may start before it counts as missed.
START_GRACE = timedelta(hours=3)
# A clock a little ahead of the scheduler must not turn a run into a missed one.
EARLY_START = timedelta(minutes=10)
# A run takes minutes; one that is still going after this is stuck.
RUN_LIMIT = timedelta(hours=2)
# CI, image build and rollout of a data commit.
PUBLISH_LIMIT = timedelta(minutes=90)
# Deploy refuses data older than this (web/src/data/resolve.ts).
DEPLOY_LIMIT = timedelta(days=10)
AGE_WARNING = timedelta(days=7)
# A source still degraded after this has missed two runs, and the listings
# carried for it run out with the lookahead window.
DEGRADED_LIMIT = timedelta(days=3)


@dataclass(frozen=True)
class Finding:
    level: str  # "error", "warning" or "notice"
    code: str
    message: str


def last_due(now: datetime) -> datetime:
    """Return the latest scheduled start that should have happened by now."""
    limit = now - START_GRACE
    candidates = (
        (limit - timedelta(days=days)).replace(
            hour=hour, minute=0, second=0, microsecond=0
        )
        for days in range(8)
        for weekday, hour in SCHEDULE
        if (limit - timedelta(days=days)).weekday() == weekday
    )
    return max(start for start in candidates if start <= limit)


def check_run(
    receipt: dict[str, Any] | None, *, content: datetime, now: datetime
) -> Finding:
    """Judge the scraper by its receipt; unchanged content is not a problem."""
    due = last_due(now)
    if receipt is None:
        if content >= due - EARLY_START:
            return Finding(
                "warning", "no-receipt", "The data is new, but no run left a receipt"
            )
        return Finding(
            "error",
            "missed",
            f"No receipt and no new data since {due:%a %d %b %H:%M} UTC",
        )
    started = datetime.fromisoformat(receipt["startedAt"])
    if receipt["status"] == "failed":
        problem = receipt.get("problem", "no reason given")
        return Finding(
            "error", "failed", f"The run of {started:%a %d %b %H:%M} failed: {problem}"
        )
    if receipt["status"] == "running" and now - started > RUN_LIMIT:
        return Finding(
            "error", "hung", f"The run of {started:%a %d %b %H:%M} never finished"
        )
    if started < due - EARLY_START:
        return Finding(
            "error",
            "missed",
            f"No run started since {due:%a %d %b %H:%M} UTC; "
            f"the last one was {started:%a %d %b %H:%M}",
        )
    if receipt["status"] == "running":
        return Finding("notice", "running", "A run is under way")
    if receipt["status"] != "succeeded":
        return Finding("error", "receipt", f"Unknown status {receipt['status']!r}")
    changed = receipt.get("contentChangedAt") or "never recorded"
    return Finding(
        "notice",
        "healthy",
        f"Sources read at {receipt.get('observedAt')}; content last changed: {changed}",
    )


def check_sources(receipt: dict[str, Any] | None, *, now: datetime) -> list[Finding]:
    """Report sources a run could not read; their listings are only carried."""
    findings = []
    for row in (receipt or {}).get("degraded", []):
        since = datetime.fromisoformat(row["since"])
        level = "error" if now - since > DEGRADED_LIMIT else "warning"
        findings.append(
            Finding(
                level,
                "degraded",
                f"{row['source']} has been {row['state']} since {since:%a %d %b %H:%M}",
            )
        )
    return findings


def check_site(
    served: str | None, expected: str, *, committed: datetime, now: datetime
) -> Finding:
    """The homepage must serve master's data once a release had time to land."""
    if served is None:
        return Finding("error", "unreachable", "The homepage gives no data revision")
    if served == expected:
        return Finding("notice", "current", "The homepage serves master's data")
    if now - committed <= PUBLISH_LIMIT:
        return Finding("notice", "releasing", "Newer data is on its way to the site")
    return Finding(
        "error",
        "stale",
        f"The homepage serves data {served[:12]}, master has {expected[:12]} "
        f"since {committed:%a %d %b %H:%M %Z}",
    )


def check_age(content: datetime, now: datetime) -> Finding | None:
    """Warn before the data gets too old to deploy, however healthy the runs are."""
    age = now - content
    if age > DEPLOY_LIMIT:
        return Finding(
            "error",
            "undeployable",
            f"The data is {age.days} days old, so Deploy refuses it. An urgent fix "
            "needs a manual run with allow_stale_data (README, Deployment)",
        )
    if age > AGE_WARNING:
        return Finding(
            "warning",
            "ageing",
            f"The data is {age.days} days old; Deploy refuses it after "
            f"{DEPLOY_LIMIT.days} days",
        )
    return None


def served_revision(site: str) -> str | None:
    """Return the homepage's data revision; retried, so one blip is no alert."""
    for attempt in range(3):
        if attempt:
            time.sleep(float(os.environ.get("RETRY_SECONDS", "20")))
        try:
            found = re.search(r'name="data-revision" content="(\w+)"', get_text(site))
        except (URLError, TimeoutError) as error:
            print(f"{site}: {getattr(error, 'code', None) or error}")
            continue
        if found:
            return found[1]
    return None


def main() -> int:
    now = datetime.now(UTC)
    manifest = json.loads((DATA_ROOT / "web_events.json").read_text(encoding="utf-8"))
    content = datetime.fromisoformat(manifest["meta"]["updatedAtISO"])
    committed = datetime.fromisoformat(
        subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", str(DATA_ROOT)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    receipt = scraper_receipt()
    findings = [
        check_run(receipt, content=content, now=now),
        *check_sources(receipt, now=now),
        check_site(
            served_revision(os.environ["SITE"]),
            data_revision(),
            committed=committed,
            now=now,
        ),
        check_age(content, now),
    ]
    lines = []
    for finding in filter(None, findings):
        print(f"::{finding.level} title={finding.code}::{finding.message}")
        lines.append(f"- **{finding.level}: {finding.code}.** {finding.message}")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as file:
            file.write("\n".join(["## Freshness", "", *lines, ""]))
    return int(any(finding and finding.level == "error" for finding in findings))


if __name__ == "__main__":
    sys.exit(main())
