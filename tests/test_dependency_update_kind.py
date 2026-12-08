import subprocess
import sys
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from dependency_update_kind import (  # noqa: E402
    bun_review_reasons,
    python_review_reasons,
)


PYPI = '{ registry = "https://pypi.org/simple" }'


def lock(version: str, name: str = "example", source: str = PYPI) -> str:
    return f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {source}\n'


def bun_lock(*entries: str) -> str:
    # The shape bun writes, trailing commas included.
    packages = "".join(f"\n    {entry}," for entry in entries)
    return (
        '{\n  "lockfileVersion": 1,\n  "workspaces": {\n    "": {\n'
        '      "name": "web",\n    },\n  },\n  "packages": {' + packages + "\n  }\n}\n"
    )


ASTRO_5 = '"astro": ["astro@5.18.1", "", { "dependencies": { "yaml": "^2.8.1" } }, "sha512-a"]'
ASTRO_5_NEXT = '"astro": ["astro@5.18.2", "", { "dependencies": { "yaml": "^2.8.1" } }, "sha512-b"]'
NESTED_SAME = '"vite/esbuild": ["esbuild@0.25.12", "", {}, "sha512-c"]'
ESBUILD = '"esbuild": ["esbuild@0.25.10", "", {}, "sha512-d"]'
YAML = '"yaml": ["yaml@2.8.1", "", {}, "sha512-e"]'
ASTRO_MIRROR = '"astro": ["astro@5.18.2", "https://mirror.example/", {}, "sha512-f"]'
ASTRO_GIT = (
    '"astro": ["astro@github:withastro/astro#abc123", {}, "withastro-astro-abc123"]'
)
ASTRO_GIT_NEXT = (
    '"astro": ["astro@github:withastro/astro#def456", {}, "withastro-astro-def456"]'
)
ASTRO_FORK = (
    '"astro": ["astro@github:someone/astro#def456", {}, "someone-astro-def456"]'
)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("1.2.3", "1.3.0", False),
        ("1.2.3", "2.0.0", True),
        ("0.12.1", "0.12.2", False),
        ("0.12.1", "0.13.0", True),
        ("1.2.3", "1.3.0rc1", True),
        ("1.2.3", "1.2.2", True),
        ("3.19", "3.20", False),
        ("2.9.2", "2.10", False),
        ("2026.3", "2026.5", False),
        ("2.9.0.post0", "2.9.0.post1", False),
        ("26.3", "26.4", False),
        ("1.2", "1.3.dev1", True),
        ("1.2", "invalid", True),
        ("1.2", "1!1.3", True),
    ],
)
def test_classifies_python_updates(before: str, after: str, expected: bool) -> None:
    assert bool(python_review_reasons(lock(before), lock(after))) is expected


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param("", lock("2.0.0"), ["example: new Python package"], id="new"),
        pytest.param(
            lock("1.2.3"),
            lock("1.2.4") + lock("2.0.0"),
            ["example: major 1.2.3 -> 2.0.0"],
            id="second-version-major",
        ),
        pytest.param(
            lock("1.2.3") + lock("2.0.0"),
            lock("1.2.4") + lock("2.0.0"),
            ["example: several versions locked"],
            id="several-versions",
        ),
        pytest.param(
            lock("1.2.3"),
            lock("1.2.3", source='{ registry = "https://mirror.example/simple" }'),
            ["example: Python source changed"],
            id="other-index",
        ),
        pytest.param(
            lock("1.2.3"),
            lock("1.2.3", source='{ git = "https://github.com/x/example" }'),
            ["example: Python source changed"],
            id="git",
        ),
        pytest.param(
            lock("1.2.3") + lock("1.0", "gone"), lock("1.2.4"), [], id="removed"
        ),
    ],
)
def test_classifies_python_lockfile_shape(
    before: str, after: str, expected: list[str]
) -> None:
    assert python_review_reasons(before, after) == expected


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param([ASTRO_5], [ASTRO_5_NEXT], [], id="registry-update"),
        pytest.param(
            [ASTRO_5, ESBUILD], [ASTRO_5, ESBUILD, NESTED_SAME], [], id="rehoisted"
        ),
        pytest.param([ASTRO_5, YAML], [ASTRO_5_NEXT], [], id="removed"),
        pytest.param(
            [ASTRO_5], [ASTRO_5_NEXT, YAML], ["yaml: new frontend package"], id="new"
        ),
        pytest.param(
            [ASTRO_5], [ASTRO_MIRROR], ["astro: frontend source changed"], id="registry"
        ),
        pytest.param(
            [ASTRO_5], [ASTRO_GIT], ["astro: frontend source changed"], id="to-git"
        ),
        pytest.param([ASTRO_GIT], [ASTRO_GIT_NEXT], [], id="same-repo"),
        pytest.param(
            [ASTRO_GIT], [ASTRO_FORK], ["astro: frontend source changed"], id="fork"
        ),
        pytest.param(
            ['"@astrojs/check": ["@astrojs/check@0.9.4", "", {}, "sha512-g"]'],
            ['"@astrojs/check": ["@astrojs/check@0.9.5", "", {}, "sha512-h"]'],
            [],
            id="scoped",
        ),
    ],
)
def test_classifies_bun_updates(
    before: list[str], after: list[str], expected: list[str]
) -> None:
    assert bun_review_reasons(bun_lock(*before), bun_lock(*after)) == expected


def test_cli_prints_the_verdict_and_logs_reasons(tmp_path: Path) -> None:
    files = {
        "uv-before": lock("1.2.3"),
        "uv-after": lock("1.2.4"),
        "bun-before": bun_lock(ASTRO_5),
        "bun-after": bun_lock(ASTRO_5_NEXT, YAML),
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    result = subprocess.run(
        [sys.executable, SCRIPTS / "dependency_update_kind.py", *files],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout == "true\n"
    assert result.stderr == "needs review: yaml: new frontend package\n"
