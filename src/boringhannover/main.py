"""Main orchestration module for BoringHannover.

Entry point for the weekly event aggregation workflow:
1. Fetch events from all configured sources
2. Categorize into movies and "On The Radar"
3. Export the web snapshot and the weekly archive
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import NoReturn

from dotenv import load_dotenv

from boringhannover.aggregator import fetch_all_events
from boringhannover.backup import backup_run
from boringhannover.carry_forward import unread_sources
from boringhannover.constants import BERLIN_TZ
from boringhannover.github_sync import publish_web_data, should_sync
from boringhannover.output import export_run, record_source_outcomes
from boringhannover.run_receipt import RunReceipt
from boringhannover.source_outcomes import publication_refusal


__all__ = ["main", "run"]


def _configure_logging() -> None:
    """Log to stdout, where the container platform collects it, at LOG_LEVEL."""
    requested = os.getenv("LOG_LEVEL") or "INFO"
    level = logging.getLevelNamesMapping().get(requested.strip().upper())
    logging.basicConfig(
        level=logging.INFO if level is None else level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stdout,
    )
    if level is None:
        logger.warning("Unknown LOG_LEVEL %r; using INFO", requested)


logger = logging.getLogger(__name__)


def run(*, local: bool = False) -> bool:
    """Execute the complete scraping and export workflow.

    This is the main orchestration function that:
    1. Fetches events from movies (Astor) and concerts (venues)
    2. Categorizes them into movies and "On The Radar"
    3. Exports the web snapshot and the weekly archive
    4. Checks the run's source outcomes allow replacing the public site
    5. Validates prior publication, carries forward omitted known occasions
       and unread sources' upcoming listings, and publishes the result to
       GitHub as one commit
    6. Backs up the reconciled output

    Args:
        local: If True, skips prior GitHub reads, backup and GitHub sync.

    Returns:
        True if the workflow completed successfully. A non-local run that
        cannot publish to GitHub returns False, so the caller exits non-zero
        rather than reporting success while the site serves stale data. A
        run whose sources make publishing unsafe also returns False, before
        backing up or publishing, so the site keeps its current data. Unreadable
        or inconsistent prior publication also fails before backup or sync.
        A failed backup returns False after publication. Another run
        using the same output directory is refused before fetching any sources.
    """
    try:
        Path("output").mkdir(exist_ok=True)
        # Keep this file: unlinking it lets new callers lock a different inode
        # while an existing process still holds the original lock.
        with Path("output/.run.lock").open("a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                    raise
                logger.error("Another run is using output; refusing overlapping scrape")
                return False
            receipt = RunReceipt(local=local)
            receipt.start()
            succeeded = _run(receipt, local=local)
            receipt.finish(succeeded=succeeded)
            return succeeded
    except OSError:
        logger.exception("Cannot acquire scraper run lock")
        return False


def _run(receipt: RunReceipt, *, local: bool) -> bool:
    try:
        logger.info("Starting BoringHannover scraper")
        if local:
            logger.info("Running in local mode (GitHub sync disabled)")
        logger.info("Fetching events from all sources...")

        # Step 1: One clock for the run: 14 days for movies/Radar, 30 for occasions.
        now = datetime.now(BERLIN_TZ)
        events_data = fetch_all_events(now=now)
        unread = unread_sources(events_data["source_outcomes"])
        receipt.sources_unread(unread)

        # Log summary
        movies_count = len(events_data.get("movies_this_week", []))
        radar_count = len(events_data.get("big_events_radar", []))

        logger.info("Summary:")
        logger.info("  - Movies: %d", movies_count)
        logger.info("  - Concerts (On Radar): %d", radar_count)

        # Step 2: Export to files. A run that may not be published still
        # writes its local output, partial results included, for diagnosis.
        logger.info("Exporting data...")
        export_run(events_data, now=now)
        record_source_outcomes(events_data, now=now)

        # Step 3: Refuse to replace the public site on a critical or total
        # collection failure. Its output is neither published nor backed up
        # as a recovery point.
        refusal = publication_refusal(events_data)
        if refusal is not None:
            if local:
                logger.warning("This run would not be published: %s", refusal)
            else:
                logger.error(
                    "Not publishing: %s. The site keeps its current data", refusal
                )
                return receipt.failed_because("sources were not read completely")
        else:
            receipt.observed()

        # Step 4: Validate and reconcile against the branch head, then commit.
        # A production run that scrapes but does not publish is a failed run:
        # the site keeps serving stale data, so this must exit non-zero for the
        # scheduler to report it. The backup then preserves what was reconciled;
        # a failed backup must not hold back fresh data, but it still fails the
        # run so the gap in the history is noticed.
        if not local:
            if not should_sync():
                logger.error(
                    "GITHUB_TOKEN and GITHUB_REPO are not both set; "
                    "cannot publish and will not report success"
                )
                return False

            logger.info("Publishing data to GitHub...")
            publication = publish_web_data(
                "output",
                refresh=lambda: export_run(events_data, now=now),
                definitions=events_data.get("city_occasions", []),
                now=now,
                events=events_data["big_events_radar"],
                unread=unread,
            )
            if publication.published:
                receipt.published(
                    publication.revision,
                    changed=publication.changed,
                    carried=publication.carried,
                )
            backed_up = backup_run("output")

            if not publication.published:
                logger.error(
                    "GitHub publication failed - frontend will show stale data"
                )
                return receipt.failed_because("the data was not published")
            logger.info("GitHub publication completed - frontend rebuild triggered")

            if not backed_up:
                logger.error("Backup failed - this run's output is not preserved")
                return receipt.failed_because("published, but the backup failed")

            if publication.quarantined:
                logger.error(
                    "Published with %d occasion(s) held at their previous record: %s",
                    len(publication.quarantined),
                    ", ".join(publication.quarantined),
                )
                return receipt.failed_because(
                    "published, but occasions were held at their previous record"
                )

        logger.info("Workflow completed successfully")

    except Exception:
        logger.exception("Workflow failed")
        return False
    else:
        return True


def _parse_args() -> argparse.Namespace:
    """Parse command-line arguments.

    Returns:
        Parsed arguments namespace.
    """
    parser = argparse.ArgumentParser(
        description="BoringHannover - Weekly event digest for Hannover",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run locally (save outputs to ./output and skip GitHub sync)",
    )
    return parser.parse_args()


def main() -> NoReturn:
    """Main entry point for the application.

    Loads environment, runs the workflow, and exits with appropriate status code.
    """
    load_dotenv()
    _configure_logging()
    args = _parse_args()

    success = run(local=bool(getattr(args, "local", False)))
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
