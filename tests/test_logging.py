"""The scraper logs to stdout at LOG_LEVEL and leaves no log file behind."""

from __future__ import annotations

import subprocess
import sys
from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
    from pathlib import Path

SCRIPT = """
import logging
from boringhannover import main
main._configure_logging()
for level in ("debug", "info", "error"):
    getattr(logging.getLogger("probe"), level)("%s line", level)
"""


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        (None, ["info", "error"]),
        ("", ["info", "error"]),
        ("debug", ["debug", "info", "error"]),
        ("ERROR", ["error"]),
        ("LOUD", ["info", "error"]),
    ],
)
def test_logs_go_to_stdout_at_the_configured_level(
    level: str | None, expected: list[str], tmp_path: Path
) -> None:
    # A fresh process: pytest owns this one's root logger.
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=tmp_path,
        env={} if level is None else {"LOG_LEVEL": level},
        capture_output=True,
        text=True,
        check=True,
    )

    lines = [line for line in result.stdout.splitlines() if " - probe - " in line]
    assert [line.rsplit(" - ", 1)[1].split()[0] for line in lines] == expected
    assert ("Unknown LOG_LEVEL 'LOUD'" in result.stdout) is (level == "LOUD")
    assert result.stderr == ""
    assert list(tmp_path.iterdir()) == []
