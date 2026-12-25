"""One public record of the latest production run, so its absence is noticeable.

The site alone cannot show whether the scraper is healthy: a run that finds
nothing new publishes nothing. Each production run therefore writes
``receipt.json`` to the ref ``refs/scraper/last-run`` when it starts and again
when it ends. The ref is no branch, so it triggers no workflow and adds no
commit to master. ``scripts/check_freshness.py`` reads it from outside the server.

- ``status``: running, succeeded or failed; ``problem`` names a failure.
- ``startedAt``, ``finishedAt``: this run.
- ``observedAt``: the last time every critical source was read.
- ``contentChangedAt``: the last time that led to a commit on master.
- ``revision``: the master commit that holds the published data.
- ``release``: the image that ran, which confirms its deployment.
- ``degraded``: the sources not fully read, each with its ``state`` (failed,
  partial or empty) and ``since`` when, without interruption. An empty source
  counts only while published listings of it are carried forward.

The repository is public: only these fields are written, never an error text.
A receipt that cannot be written is logged and stays old, which the check
reports; it never holds back a publication.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from typing import TYPE_CHECKING, Final

import httpx

from boringhannover.constants import BERLIN_TZ
from boringhannover.github_sync import (
    COMMIT_IDENTITY,
    created_sha,
    github_client,
    should_sync,
)
from boringhannover.snapshot import Record, as_object, as_sha, decode_json


if TYPE_CHECKING:
    from collections.abc import Collection, Mapping


__all__ = ["RunReceipt"]

logger = logging.getLogger(__name__)

RECEIPT_REF: Final[str] = "scraper/last-run"
RECEIPT_FILE: Final[str] = "receipt.json"
# What a new run keeps from the previous receipt until it has its own answer.
_CARRIED: Final[tuple[str, ...]] = (
    "observedAt",
    "contentChangedAt",
    "revision",
    "degraded",
)


def _now() -> str:
    return datetime.now(BERLIN_TZ).isoformat()


def _degraded(
    previous: object,
    unread: Mapping[str, str],
    carried: Collection[str] | None,
    started: object,
) -> list[Record]:
    """This run's degraded sources, keeping since when each has been one.

    ``carried`` is None when nothing was published, which cannot tell whether
    an empty source still has listings to carry: it then stays as it was.
    """
    since = {
        row.get("source"): row.get("since")
        for row in (previous if isinstance(previous, list) else [])
        if isinstance(row, dict)
    }
    return [
        {"source": source, "state": state, "since": since.get(source) or started}
        for source, state in sorted(unread.items())
        if state != "empty" or source in (since if carried is None else carried)
    ]


class RunReceipt:
    """The receipt of one run; does nothing for a local run."""

    def __init__(self, *, local: bool = False) -> None:
        self._enabled = not local and should_sync()
        self._problem = "stopped by an unexpected error"
        self._unread: Mapping[str, str] | None = None
        self._carried: Collection[str] | None = None
        self._fields: Record = {
            "version": 1,
            "status": "running",
            "startedAt": _now(),
            "release": os.getenv("BORINGHANNOVER_RELEASE") or None,
        }

    def start(self) -> None:
        """Publish that a run is under way, so one that hangs or dies shows."""
        if self._enabled:
            self._write(carry=True)

    def observed(self) -> None:
        self._fields["observedAt"] = _now()

    def sources_unread(self, unread: Mapping[str, str]) -> None:
        self._unread = unread

    def published(
        self,
        revision: str | None,
        *,
        changed: bool,
        carried: Collection[str] = (),
    ) -> None:
        self._carried = carried
        self._fields["revision"] = revision
        if changed:
            self._fields["contentChangedAt"] = _now()

    def failed_because(self, problem: str) -> bool:
        """Name the failure in fixed words; returns False for the caller to return."""
        self._problem = problem
        return False

    def finish(self, *, succeeded: bool) -> None:
        self._fields["status"] = "succeeded" if succeeded else "failed"
        self._fields["finishedAt"] = _now()
        if not succeeded:
            self._fields["problem"] = self._problem
        # A run that read no source leaves the previous list in place.
        if self._unread is not None:
            self._fields["degraded"] = _degraded(
                self._fields.get("degraded"),
                self._unread,
                self._carried,
                self._fields["startedAt"],
            )
        if self._enabled:
            self._write()

    def _write(self, *, carry: bool = False) -> None:
        prefix = f"/repos/{os.environ['GITHUB_REPO']}"
        try:
            with github_client() as github:
                if carry:
                    previous = _read(github, prefix)
                    self._fields |= {
                        key: previous[key] for key in _CARRIED if key in previous
                    }
                _replace(github, prefix, self._fields)
        except (httpx.HTTPError, ValueError) as exc:
            logger.error("Could not write the run receipt: %s", type(exc).__name__)


def _read(github: httpx.Client, prefix: str) -> Record:
    ref = github.get(f"{prefix}/git/ref/{RECEIPT_REF}")
    if ref.status_code == httpx.codes.NOT_FOUND:
        return {}
    ref.raise_for_status()
    commit = as_sha(as_object(as_object(ref.json()).get("object")).get("sha"))
    response = github.get(
        f"{prefix}/contents/{RECEIPT_FILE}",
        params={"ref": commit},
        headers={"Accept": "application/vnd.github.raw+json"},
    )
    response.raise_for_status()
    return decode_json(response.content)


def _replace(github: httpx.Client, prefix: str, fields: Record) -> None:
    """Point the ref at a commit without parents: only the latest receipt matters."""
    content = json.dumps(fields, indent=2) + "\n"
    entry = {"path": RECEIPT_FILE, "mode": "100644", "type": "blob", "content": content}
    tree = created_sha(github, f"{prefix}/git/trees", tree=[entry])
    commit = created_sha(
        github,
        f"{prefix}/git/commits",
        message=f"Scraper run {fields['status']}",
        tree=tree,
        parents=[],
        author=COMMIT_IDENTITY,
        committer=COMMIT_IDENTITY,
    )
    response = github.patch(
        f"{prefix}/git/refs/{RECEIPT_REF}", json={"sha": commit, "force": True}
    )
    # GitHub answers 422 "Reference does not exist" before the first receipt.
    if response.status_code in (
        httpx.codes.NOT_FOUND,
        httpx.codes.UNPROCESSABLE_ENTITY,
    ):
        response = github.post(
            f"{prefix}/git/refs", json={"ref": f"refs/{RECEIPT_REF}", "sha": commit}
        )
    response.raise_for_status()
