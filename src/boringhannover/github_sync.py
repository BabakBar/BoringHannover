"""Publish one run's web data to GitHub as a single commit.

The frontend rebuilds from the default branch, so a scrape lands as exactly one
commit: the manifest, the programmes it references and the removal of every
programme it no longer references. The commit's parent is the head the run
reconciled against, and the branch only moves forward onto it, so no reader
ever sees a manifest without its programmes.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple
from urllib.parse import quote

import httpx

from boringhannover.carry_forward import carry_listings
from boringhannover.publication import reconcile_occasions
from boringhannover.snapshot import (
    PublishedState,
    as_object,
    as_sha,
    decode_json,
    get_json,
    git_blob_sha,
    read_publication,
    text_field,
    validate_programmes,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence
    from datetime import datetime

    from boringhannover.models import Event
    from boringhannover.occasions import OccasionDefinition


__all__ = [
    "COMMIT_IDENTITY",
    "BranchMovedError",
    "Publication",
    "carry_forward_occasions",
    "created_sha",
    "github_client",
    "publish_web_data",
    "should_sync",
]

logger = logging.getLogger(__name__)

GITHUB_API_BASE: Final[str] = "https://api.github.com"
WEB_EVENTS_REPO_PATH: Final[str] = "web/output/web_events.json"
WEB_OCCASIONS_REPO_DIR: Final[str] = "web/output/occasions"
# Names the scraper, not the owner of the token. The address belongs to no GitHub
# account, so the commits are not attributed to a person either.
COMMIT_IDENTITY: Final[dict[str, str]] = {
    "name": "BoringHannover scraper",
    "email": "scraper@boringhannover.de",
}
COMMIT_MESSAGE: Final[str] = "chore: update weekly event data [automated]"
# Each attempt re-reads and re-reconciles; a branch that keeps moving means
# another writer is active, which is an incident rather than something to outwait.
PUBLISH_ATTEMPTS: Final[int] = 3


class BranchMovedError(Exception):
    """Another commit landed on the branch after this run pinned its head."""


class Publication(NamedTuple):
    """What a run left on the branch.

    `published` is also true when nothing changed. `revision` is the commit that
    holds the data, `quarantined` the occasions held at their published record,
    `carried` the unread sources whose published listings it still holds.
    """

    published: bool
    quarantined: list[str]
    changed: bool = False
    revision: str | None = None
    carried: frozenset[str] = frozenset()


def github_client() -> httpx.Client:
    return httpx.Client(
        base_url=GITHUB_API_BASE,
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30,
    )


def should_sync() -> bool:
    """Check if GitHub sync is configured.

    Returns:
        True if GITHUB_TOKEN and GITHUB_REPO are set.
    """
    return bool(os.getenv("GITHUB_TOKEN") and os.getenv("GITHUB_REPO"))


def _reconcile(
    github: httpx.Client,
    repo: str,
    output_dir: str | Path,
    *,
    definitions: Sequence[OccasionDefinition],
    now: datetime,
    events: Sequence[Event],
) -> tuple[PublishedState, list[str]]:
    state = read_publication(github, repo)
    quarantined = reconcile_occasions(
        output_dir, state.occasions, definitions=definitions, now=now, events=events
    )
    return state, quarantined


def carry_forward_occasions(
    output_dir: str | Path,
    *,
    definitions: Sequence[OccasionDefinition],
    now: datetime,
    events: Sequence[Event] = (),
    client: httpx.Client | None = None,
    repo: str | None = None,
) -> list[str]:
    """Reconcile the candidate with the validated publication, without writing it."""
    repository = repo or os.environ["GITHUB_REPO"]
    with nullcontext(client) if client is not None else github_client() as github:
        _, quarantined = _reconcile(
            github,
            repository,
            output_dir,
            definitions=definitions,
            now=now,
            events=events,
        )
    return quarantined


def publish_web_data(
    output_dir: str | Path,
    *,
    refresh: Callable[[], object],
    definitions: Sequence[OccasionDefinition],
    now: datetime,
    events: Sequence[Event] = (),
    unread: Collection[str] = (),
    client: httpx.Client | None = None,
    repo: str | None = None,
) -> Publication:
    """Reconcile against the branch head and publish the result as one commit.

    `refresh` rewrites the run's unreconciled export, so a retry after another
    writer moved the branch reconciles the fresh candidate against its commit.
    Published listings of the `unread` sources are carried from that commit.
    Unreadable prior state or an incoherent candidate raises before anything
    is written.
    """
    repository = repo or os.environ["GITHUB_REPO"]
    output = Path(output_dir)
    quarantined: list[str] = []
    with nullcontext(client) if client is not None else github_client() as github:
        for attempt in range(1, PUBLISH_ATTEMPTS + 1):
            if attempt > 1:
                refresh()
            state, quarantined = _reconcile(
                github,
                repository,
                output,
                definitions=definitions,
                now=now,
                events=events,
            )
            carried = carry_listings(output, state.manifest, unread, now=now)
            try:
                commit = _commit_snapshot(github, repository, output, state)
            except BranchMovedError as moved:
                logger.warning(
                    "%s (attempt %d of %d)", moved, attempt, PUBLISH_ATTEMPTS
                )
                continue
            except httpx.HTTPStatusError as exc:
                logger.error(
                    "GitHub API error: HTTP %d - %s",
                    exc.response.status_code,
                    exc.response.text[:200] or "no details",
                )
                return Publication(False, quarantined)
            except httpx.RequestError as exc:
                logger.error("GitHub publication failed: %s", type(exc).__name__)
                return Publication(False, quarantined)
            return Publication(
                True,
                quarantined,
                commit is not None,
                commit or state.revision,
                carried,
            )
    logger.error("The branch kept moving; this run published nothing")
    return Publication(False, quarantined)


def _commit_snapshot(
    github: httpx.Client, repo: str, output: Path, state: PublishedState
) -> str | None:
    """Commit the reconciled snapshot on the pinned head; None if nothing changed."""
    prefix = f"/repos/{repo}"
    manifest_raw = (output / "web_events.json").read_bytes()
    snapshot: dict[str, bytes] = {}

    def read_local(path: str) -> dict[str, object]:
        raw = (output / path).read_bytes()
        snapshot[f"web/output/{path}"] = raw
        return decode_json(raw)

    # The writer applies the reader's coherence rule to exactly what it commits.
    validate_programmes(decode_json(manifest_raw), read_local)
    snapshot[WEB_EVENTS_REPO_PATH] = manifest_raw

    changed = {
        path: raw
        for path, raw in sorted(snapshot.items())
        if not _unchanged(github, prefix, state, path, raw)
    }
    removed = sorted(
        path
        for path in state.files
        if path.startswith(f"{WEB_OCCASIONS_REPO_DIR}/")
        and "/" not in path.removeprefix(f"{WEB_OCCASIONS_REPO_DIR}/")
        and path.endswith(".json")
        and path not in snapshot
    )
    if not changed and not removed:
        _check_head(github, prefix, state)
        logger.info("No content changes since %s; nothing to commit", state.revision)
        return None

    entries: list[dict[str, str | None]] = [
        {
            "path": path,
            "mode": "100644",
            "type": "blob",
            "sha": _create_blob(github, prefix, raw),
        }
        for path, raw in changed.items()
    ]
    entries += [
        {"path": path, "mode": "100644", "type": "blob", "sha": None}
        for path in removed
    ]
    tree = created_sha(
        github, f"{prefix}/git/trees", base_tree=state.tree, tree=entries
    )
    commit = created_sha(
        github,
        f"{prefix}/git/commits",
        message=COMMIT_MESSAGE,
        tree=tree,
        parents=[state.revision],
        author=COMMIT_IDENTITY,
        committer=COMMIT_IDENTITY,
    )
    _advance(github, prefix, state, commit)
    logger.info(
        "Published %d changed and %d removed files as %s on %s",
        len(changed),
        len(removed),
        commit,
        state.revision,
    )
    return commit


def _unchanged(
    github: httpx.Client, prefix: str, state: PublishedState, path: str, raw: bytes
) -> bool:
    """Whether the head already holds this file, ignoring only run timestamps."""
    sha = state.files.get(path)
    if sha is None:
        return False
    if sha == git_blob_sha(raw):
        return True
    published = state.blobs.get(sha)
    if published is None:
        blob = get_json(github, f"{prefix}/git/blobs/{sha}")
        if blob.get("encoding") != "base64":
            raise ValueError("Invalid published blob response")
        published = base64.b64decode("".join(text_field(blob, "content").split()))
        if git_blob_sha(published) != sha:
            raise ValueError("Published blob does not match its Git SHA")
    current = _normalize_events_json(raw)
    return current is not None and current == _normalize_events_json(published)


def _create_blob(github: httpx.Client, prefix: str, raw: bytes) -> str:
    sha = created_sha(
        github,
        f"{prefix}/git/blobs",
        content=base64.b64encode(raw).decode("ascii"),
        encoding="base64",
    )
    if sha != git_blob_sha(raw):
        raise ValueError("GitHub stored a blob that differs from the snapshot")
    return sha


def created_sha(github: httpx.Client, path: str, **payload: object) -> str:
    response = github.post(path, json=payload)
    response.raise_for_status()
    return as_sha(as_object(response.json()).get("sha"))


def _check_head(
    github: httpx.Client, prefix: str, state: PublishedState, commit: str | None = None
) -> bool:
    branch = quote(state.branch)
    ref = get_json(github, f"{prefix}/git/ref/heads/{branch}")
    current = as_sha(as_object(ref.get("object")).get("sha"))
    if current == commit:
        return True
    if current != state.revision:
        msg = f"{state.branch} moved from {state.revision} to {current}"
        raise BranchMovedError(msg)
    return False


def _advance(
    github: httpx.Client, prefix: str, state: PublishedState, commit: str
) -> None:
    """Move the branch forward onto the commit, never over another writer's."""
    branch = quote(state.branch)
    try:
        response = github.patch(
            f"{prefix}/git/refs/heads/{branch}", json={"sha": commit, "force": False}
        )
        response.raise_for_status()
    except httpx.HTTPError:
        # A lost or failed response may still have moved the ref: ask the branch.
        if _check_head(github, prefix, state, commit):
            logger.info("The branch already points at %s", commit)
            return
        raise


def _normalize_events_json(raw: bytes) -> str | None:
    """Normalize JSON for change detection, ignoring volatile metadata fields."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None

    if isinstance(data, dict):
        meta = data.get("meta")
        if isinstance(meta, dict):
            # Avoid commit spam if only the "last updated" timestamp changes.
            meta.pop("updatedAt", None)
            meta.pop("updatedAtISO", None)

    return json.dumps(data, sort_keys=True, separators=(",", ":"))
