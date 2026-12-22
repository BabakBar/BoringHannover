"""The fingerprint the site publishes for a data snapshot (`data-revision`)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


__all__ = ["DATA_ROOT", "data_revision"]

DATA_ROOT = Path("web/output")


def data_revision(root: Path = DATA_ROOT) -> str:
    """Return what web/src/data/loader.ts computes for the same files.

    It hashes the manifest and each referenced programme as compact JSON pairs
    of path and content. The end-to-end test compares both on a built site.
    """

    def entry(path: str) -> tuple[str, bytes]:
        # newline="" keeps the bytes as published.
        with (root / path).open(encoding="utf-8", newline="") as file:
            content = file.read()
        pair = json.dumps([path, content], ensure_ascii=False, separators=(",", ":"))
        return content, pair.encode()

    manifest, pair = entry("web_events.json")
    digest = hashlib.sha256(pair)
    for occasion in json.loads(manifest)["occasions"]:
        digest.update(entry(occasion["programmePath"])[1])
    return digest.hexdigest()
