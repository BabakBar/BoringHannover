"""CI skips the dependency audit only when the dependencies provably did not change."""

import os
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dependencies-unchanged.sh"
DEPENDENCY_FILES = ("web/package.json", "web/bun.lock")
DATA = "web/output/web_events.json"
IDENTITY = {
    f"GIT_{role}_{field}": "ci"
    for role in ("AUTHOR", "COMMITTER")
    for field in ("NAME", "EMAIL")
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **IDENTITY},
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(repo: Path, path: str, text: str) -> str:
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    git(repo, "add", path)
    git(repo, "commit", "-qm", path)
    return git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("changed", "base", "skips_audit"),
    [
        pytest.param(DATA, None, True, id="data-only"),
        pytest.param("web/bun.lock", None, False, id="lockfile"),
        pytest.param("web/package.json", None, False, id="manifest"),
        pytest.param(DATA, "", False, id="no-base"),
        pytest.param(DATA, "0" * 40, False, id="new-branch"),
        pytest.param(DATA, "f" * 40, False, id="unfetchable-base"),
        pytest.param(DATA, "HEAD~1", False, id="not-a-sha"),
    ],
)
def test_only_provably_unchanged_dependencies_skip_the_audit(
    tmp_path: Path, changed: str, base: str | None, skips_audit: bool
) -> None:
    origin = tmp_path / "origin"
    git(tmp_path, "init", "-q", "-b", "master", str(origin))
    commit(origin, "web/package.json", "{}")
    parent = commit(origin, "web/bun.lock", "v1")
    commit(origin, changed, "v2")
    # CI checks out one commit; the base has to be fetched.
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", "--depth=1", f"file://{origin}", str(checkout))

    result = subprocess.run(
        ["bash", str(SCRIPT), parent if base is None else base, *DEPENDENCY_FILES],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (result.returncode == 0) is skips_audit, result.stderr
