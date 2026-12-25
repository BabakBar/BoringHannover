"""A new advisory must not hold back event data, and must still stop code."""

import os
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "trivy-scan.sh"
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


def scan(
    tmp_path: Path, cwd: Path, *, exits: dict[str, int], bases: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run the gate with a `docker` that exits as Trivy would for each image."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cases = "".join(f"  *{name}-ref) exit {code} ;;\n" for name, code in exits.items())
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\ncase "$*" in\n{cases}esac\n')
    docker.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if "SCAN_" not in key}
    return subprocess.run(
        ["bash", str(SCRIPT), *(f"{name}={name}-ref" for name in exits)],
        cwd=cwd,
        env={
            **env,
            "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
            **{f"SCAN_BASE_{name}": sha for name, sha in bases.items()},
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, list[str]]:
    """A depth-1 checkout like CI's, and its history's revisions, oldest first."""
    origin = tmp_path / "origin"
    git(tmp_path, "init", "-q", "-b", "master", str(origin))
    history = [
        commit(origin, path, text)
        for path, text in (
            ("src/app.py", "v1"),
            (DATA, "week 1"),
            ("src/app.py", "v2"),
            (DATA, "week 2"),
        )
    ]
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", "--depth=1", f"file://{origin}", str(checkout))
    return checkout, history


@pytest.mark.parametrize(
    ("base", "exit_code", "passes"),
    [
        pytest.param(2, 0, True, id="clean"),
        pytest.param(2, 10, True, id="data-only"),
        # The data commit sits on code that never passed.
        pytest.param(1, 10, False, id="data-on-top-of-unaccepted-code"),
        pytest.param(None, 10, False, id="no-base"),
        pytest.param("f" * 40, 10, False, id="unfetchable-base"),
        pytest.param("master", 10, False, id="not-a-sha"),
        pytest.param(2, 1, False, id="scanner-error"),
        pytest.param(2, 2, False, id="scanner-crash"),
        pytest.param(2, 125, False, id="docker-error"),
    ],
)
def test_only_a_data_change_turns_findings_into_a_warning(
    tmp_path: Path,
    repo: tuple[Path, list[str]],
    base: int | str | None,
    exit_code: int,
    passes: bool,
) -> None:
    checkout, history = repo
    sha = history[base] if isinstance(base, int) else base

    result = scan(
        tmp_path,
        checkout,
        exits={"frontend": exit_code},
        bases={"frontend": sha} if sha else {},
    )

    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert ("::warning::" in result.stdout) is (passes and exit_code == 10)


def test_each_image_is_judged_against_its_own_base(
    tmp_path: Path, repo: tuple[Path, list[str]]
) -> None:
    checkout, history = repo

    result = scan(
        tmp_path,
        checkout,
        exits={"backend": 10, "frontend": 10},
        bases={"backend": history[0], "frontend": history[2]},
    )

    assert result.returncode == 1
    assert "vulnerabilities found: backend\n" in result.stdout
    assert "::warning::HIGH/CRITICAL vulnerabilities in frontend" in result.stdout
