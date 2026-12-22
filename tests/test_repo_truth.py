"""Local links in the tracked docs must resolve to tracked files."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")


def test_local_doc_links_resolve() -> None:
    """Only what Git tracks counts, on both ends of a link.

    A gitignored CLAUDE.md or docs/ exists on some machines only: checking it,
    or accepting a link into it, would make the result depend on the checkout.
    """
    listing = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True
    )
    files = {REPO_ROOT / name for name in listing.stdout.decode().split("\0") if name}
    known = files | {parent for path in files for parent in path.parents}
    docs = [path for path in files if path.suffix == ".md"]
    assert REPO_ROOT / "README.md" in docs

    broken = [
        f"{doc.relative_to(REPO_ROOT)}: {target}"
        for doc in docs
        for target in _LINK_RE.findall(doc.read_text(encoding="utf-8"))
        if not target.startswith(("http://", "https://", "#", "<"))
        and (doc.parent / target.partition("#")[0]).resolve() not in known
    ]

    assert not broken, f"broken local doc links: {broken}"
