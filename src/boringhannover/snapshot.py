"""The published web snapshot: its JSON contract, and reading it back from Git.

This is the shared surface of the exporter, the reconciler (publication.py) and
the Git writer (github_sync.py):

- ``as_*``, ``text_field`` and ``decode_json`` check untrusted JSON, and
  ``validate_*`` the records built from it. All of them raise ValueError.
- ``read_publication`` reads and validates the branch head.
- ``get_json`` and ``git_blob_sha`` are the GitHub primitives both sides need.
- ``write_json_atomic`` writes one snapshot file.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import NoReturn
from urllib.parse import quote, urlsplit

import httpx

from boringhannover.constants import MAX_OCCASIONS


__all__ = [
    "MAX_FILE_BYTES",
    "MAX_PUBLICATION_BYTES",
    "PublishedState",
    "Record",
    "as_date",
    "as_object",
    "as_rows",
    "as_sha",
    "decode_json",
    "get_json",
    "git_blob_sha",
    "read_publication",
    "text_field",
    "validate_events",
    "validate_programmes",
    "validate_summary",
    "write_json_atomic",
]

logger = logging.getLogger(__name__)
Record = dict[str, object]


@dataclass(frozen=True)
class PublishedState:
    """The branch head one run reconciles against and commits on top of.

    `files` maps each published path to its Git blob SHA; `blobs` holds the
    verified bytes already read, by that SHA. `manifest` is empty before the
    first publication.
    """

    branch: str
    revision: str
    tree: str
    files: dict[str, str]
    occasions: dict[str, Record]
    blobs: dict[str, bytes] = field(default_factory=dict)
    manifest: Record = field(default_factory=dict)


# Bound decoding and the complete read, rather than trust remote Content-Length.
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_PUBLICATION_BYTES = 8 * 1024 * 1024
_MANIFEST = "web/output/web_events.json"


def _invalid_number(_value: str) -> NoReturn:
    raise ValueError("Non-finite number in publication JSON")


def _unique_keys(pairs: list[tuple[str, object]]) -> Record:
    result: Record = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in publication JSON")
        result[key] = value
    return result


def decode_json(raw: bytes | bytearray) -> Record:
    return as_object(
        json.loads(raw, parse_constant=_invalid_number, object_pairs_hook=_unique_keys)
    )


def as_object(value: object) -> Record:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("Publication requires a JSON object")
    return value


def as_rows(value: object) -> list[Record]:
    if not isinstance(value, list):
        raise ValueError("Publication requires a JSON array")
    return [as_object(item) for item in value]


def text_field(record: Record, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Invalid publication field: {key}")
    return value


def as_date(value: object) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Invalid publication date")
    return date.fromisoformat(value)


def as_sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value):
        raise ValueError("Invalid publication Git SHA")
    return value


def validate_events(value: object) -> list[Record]:
    rows = as_rows(value)
    for row in rows:
        for key in ("title", "date", "day", "venue"):
            text_field(row, key)
        if row.get("dateISO") is not None:
            as_date(row["dateISO"])
        for key in (
            "time",
            "endTime",
            "url",
            "eventType",
            "radarCategory",
            "genre",
            "programmeCategory",
            "description",
            "sourceName",
            "sourceId",
            "status",
            "imageUrl",
        ):
            if row.get(key) is not None:
                text_field(row, key)
        if row.get("timeConfidence") not in (None, "confirmed", "fallback"):
            raise ValueError("Invalid programme time confidence")
    return rows


def _validate_deadlines(deadlines: Record) -> None:
    def milliseconds(value: object) -> int:
        if type(value) is not int:
            raise ValueError("Occasion deadlines require integer milliseconds")
        return value

    for day, value in as_object(deadlines.get("calendar")).items():
        as_date(day)
        milliseconds(value)
    closes, ended, expires = (
        milliseconds(deadlines.get(key)) for key in ("closesAt", "endedAt", "expiresAt")
    )
    if not closes <= ended < expires:
        raise ValueError("Occasion deadlines are out of order")


def validate_summary(value: object) -> Record:
    row = as_object(value)
    for key in ("id", "slug", "name", "kind", "location", "description", "sourceUrl"):
        text_field(row, key)
    if not row["id"] or not re.fullmatch(r"[a-z0-9-]+", text_field(row, "slug")):
        raise ValueError("Invalid occasion identity")
    if "formerSlug" in row and not re.fullmatch(
        r"[a-z0-9-]+", text_field(row, "formerSlug")
    ):
        raise ValueError("Invalid former occasion slug")
    if row.get("programmePath") != f"occasions/{row['slug']}.json":
        raise ValueError("Occasion programme path does not match its slug")
    start, end = as_date(row.get("startDate")), as_date(row.get("endDate"))
    if start > end:
        raise ValueError("Occasion starts after its end")
    source = urlsplit(text_field(row, "sourceUrl"))
    if (
        source.scheme != "https"
        or not source.hostname
        or source.username
        or source.password
    ):
        raise ValueError("Invalid occasion source URL")
    if row.get("status") not in ("upcoming", "happening_now", "final_weekend", "ended"):
        raise ValueError("Invalid occasion lifecycle")
    for key in ("programmeCount", "locationCount"):
        count = row.get(key)
        if type(count) is not int or count < 0:
            raise ValueError(f"Invalid occasion count: {key}")
    validate_events(row.get("preview"))
    confidence = row.get("scheduleConfidence")
    if "scheduleConfidence" in row and confidence not in (
        "continuous",
        "discrete",
        "unknown",
    ):
        raise ValueError("Invalid occasion schedule confidence")
    if "occurrences" in row:
        occurrences = as_rows(row["occurrences"])
        if occurrences and confidence not in ("continuous", "discrete"):
            raise ValueError("Confirmed appointments require a parsed schedule")
        for occurrence in occurrences:
            if not start <= as_date(occurrence.get("date")) <= end:
                raise ValueError("Occasion appointment outside its dates")
            for key in ("startTime", "endTime"):
                if key in occurrence:
                    time = text_field(occurrence, key)
                    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time) and not (
                        key == "endTime" and time == "24:00"
                    ):
                        raise ValueError("Invalid appointment time")
    if "deadlines" in row:
        _validate_deadlines(as_object(row["deadlines"]))
    if "sourceStatus" in row and row["sourceStatus"] not in (
        "scheduled",
        "cancelled",
        "postponed",
        "rescheduled",
    ):
        raise ValueError("Invalid occasion source status")
    if "previousStartDate" in row:
        as_date(row["previousStartDate"])
    if "hoursText" in row:
        text_field(row, "hoursText")
    if "area" in row and row["area"] not in ("city", "region"):
        raise ValueError("Invalid occasion area")
    if "place" in row:
        place = as_object(row["place"])
        if not text_field(place, "street") or not text_field(place, "locality"):
            raise ValueError("Invalid occasion address")
        if not re.fullmatch(r"\d{5}", text_field(place, "postalCode")):
            raise ValueError("Invalid occasion postal code")
        for key in ("venue", "municipality"):
            if key in place:
                text_field(place, key)
    if "admission" in row:
        for condition in as_rows(row["admission"]):
            price = text_field(condition, "price")
            if price != "free" and not re.fullmatch(r"€\d+(?:\.\d{2})?", price):
                raise ValueError("Invalid occasion admission")
            if "isFrom" in condition and (
                type(condition["isFrom"]) is not bool
                or (condition["isFrom"] and price == "free")
            ):
                raise ValueError("Invalid occasion minimum price")
            if "label" in condition:
                text_field(condition, "label")
    return row


def validate_programmes(
    manifest: Record, read: Callable[[str], Record]
) -> dict[str, Record]:
    summaries = as_rows(manifest.get("occasions"))
    if len(summaries) > MAX_OCCASIONS:
        raise ValueError("Published occasion inventory exceeds read budget")
    result: dict[str, Record] = {}
    slugs: set[str] = set()
    for value in summaries:
        summary = validate_summary(value)
        identity, slug = text_field(summary, "id"), text_field(summary, "slug")
        if identity in result or slug in slugs:
            raise ValueError("Duplicate published occasion identity or slug")
        slugs.add(slug)
        programme = read(text_field(summary, "programmePath"))
        if programme.get("occasion") != summary:
            raise ValueError("Published manifest and programme disagree")
        text_field(as_object(programme.get("meta")), "updatedAt")
        items = validate_events(programme.get("programme"))
        if len(items) != summary["programmeCount"]:
            raise ValueError("Published programme count does not match its items")
        result[identity] = programme
    return result


def get_json(client: httpx.Client, path: str, **params: str) -> Record:
    """GET one GitHub API object, bounded in size; any HTTP error raises."""
    with client.stream("GET", path, params=params) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("Publication HTTP response exceeds read budget")
    return decode_json(body)


def read_publication(client: httpx.Client, repo: str) -> PublishedState:
    """Pin the branch head and validate everything it publishes.

    Raises ValueError if the head is not one coherent snapshot. A run commits
    all its files at once, so a torn head means another writer changed them:
    overwriting that needs a person, not an older snapshot.
    """
    prefix = f"/repos/{repo}"
    branch = text_field(get_json(client, prefix), "default_branch")
    commit = get_json(client, f"{prefix}/commits/{quote(branch, safe='')}")
    revision = as_sha(commit.get("sha"))
    tree_sha = as_sha(as_object(as_object(commit.get("commit")).get("tree")).get("sha"))
    tree = get_json(client, f"{prefix}/git/trees/{tree_sha}", recursive="1")
    if tree.get("truncated") is not False or tree.get("sha") != tree_sha:
        raise ValueError("Cannot establish a complete publication tree")
    rows = as_rows(tree.get("tree"))
    entries = {text_field(entry, "path"): entry for entry in rows}
    if len(entries) != len(rows):
        raise ValueError("Duplicate paths in publication Git tree")
    files = {
        path: as_sha(entry.get("sha"))
        for path, entry in entries.items()
        if path.startswith("web/output/") and entry.get("type") == "blob"
    }
    blobs: dict[str, bytes] = {}
    if _MANIFEST not in entries:
        if any(path.startswith("web/output/occasions/") for path in entries):
            raise ValueError("Missing manifest cannot establish an empty publication")
        logger.info(
            "No publication manifest at accessible commit %s; bootstrap", revision
        )
        return PublishedState(branch, revision, tree_sha, files, occasions={})
    total = 0

    def read(path: str) -> Record:
        nonlocal total
        entry = entries.get(path)
        if (
            entry is None
            or entry.get("type") != "blob"
            or entry.get("mode") != "100644"
        ):
            raise ValueError(
                "Publication reference is missing or is not a regular file"
            )
        sha = files[path]
        if sha not in blobs:
            payload = get_json(client, f"{prefix}/contents/{path}", ref=revision)
            if payload.get("type") != "file" or payload.get("encoding") != "base64":
                raise ValueError("Invalid publication file response")
            raw = base64.b64decode(
                "".join(text_field(payload, "content").split()), validate=True
            )
            if len(raw) > MAX_FILE_BYTES:
                raise ValueError("Published file exceeds read budget")
            digest = git_blob_sha(raw)
            if (
                payload.get("size") != len(raw)
                or payload.get("sha") != digest
                or sha != digest
            ):
                raise ValueError("Publication file does not match its pinned Git blob")
            blobs[sha] = raw
        total += len(blobs[sha])
        if total > MAX_PUBLICATION_BYTES:
            raise ValueError("Published files exceed read budget")
        return decode_json(blobs[sha])

    manifest = read(_MANIFEST)
    timestamp = datetime.fromisoformat(
        text_field(as_object(manifest.get("meta")), "updatedAtISO")
    )
    if timestamp.tzinfo is None:
        raise ValueError("Publication timestamp requires a timezone")
    occasions = validate_programmes(manifest, lambda path: read(f"web/output/{path}"))
    logger.info(
        "Validated prior publication %s (%d occasions)", revision, len(occasions)
    )
    return PublishedState(branch, revision, tree_sha, files, occasions, blobs, manifest)


def git_blob_sha(raw: bytes) -> str:
    """Return the ID Git gives a file with these bytes."""
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()


def write_json_atomic(path: Path, data: object) -> None:
    """Write JSON atomically after rejecting suspiciously small output."""
    json_content = json.dumps(data, indent=2, ensure_ascii=False)

    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".json",
        dir=path.parent,
        delete=False,
        encoding="utf-8",
    ) as tmp:
        tmp.write(json_content)
        tmp_path = Path(tmp.name)

    if tmp_path.stat().st_size < 50:
        tmp_path.unlink()
        msg = f"Generated JSON too small: {path.name}"
        raise ValueError(msg)

    shutil.move(str(tmp_path), str(path))
