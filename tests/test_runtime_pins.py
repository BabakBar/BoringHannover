import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from settled_release import settled_release  # noqa: E402
from update_runtime_pins import (  # noqa: E402
    TRIVY_SCRIPT,
    runtime_update,
    update_pins,
    update_trivy_pin,
)


ROOT = Path(__file__).resolve().parents[1]


def test_updates_all_shared_runtime_pins_in_a_real_checkout(tmp_path: Path) -> None:
    paths = [
        "Dockerfile",
        "Dockerfile.web",
        "docker-compose.yml",
        "web/.bun-version",
        ".github/workflows/ci.yml",
        ".github/workflows/security.yml",
        ".github/workflows/traffic-analytics.yml",
        ".github/workflows/dependency-refresh.yml",
    ]
    for name in paths:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        versions = {
            (ROOT / "web/.bun-version").read_text().strip(): "1.4.0",
            re.search(r'UV_VERSION: "([\d.]+)"', ci)[1]: "0.12.0",
            re.search(r'ZIZMOR_VERSION: "([\d.]+)"', ci)[1]: "1.30.0",
        }
        content = (ROOT / name).read_text()
        for current, baseline in versions.items():
            content = content.replace(current, baseline)
        target.write_text(content)
    assert not update_pins(tmp_path, bun="1.4.99", uv="0.12.99", zizmor="1.30.99")
    assert (tmp_path / "web/.bun-version").read_text().strip() == "1.4.99"
    assert "oven/bun:1.4.99-alpine" in (tmp_path / "Dockerfile.web").read_text()
    assert "oven/bun:1.4.99-alpine" in (tmp_path / "docker-compose.yml").read_text()
    assert "astral-sh/uv:0.12.99" in (tmp_path / "Dockerfile").read_text()
    for name in paths[4:8]:
        assert "0.12.99" in (tmp_path / name).read_text()
    assert 'ZIZMOR_VERSION: "1.30.99"' in (tmp_path / paths[4]).read_text()


@pytest.mark.parametrize(
    ("current", "latest", "expected"),
    [
        ("1.4.0", "1.4.1", ("1.4.1", False)),
        # Minor and major releases are taken but held for review.
        ("1.4.0", "1.5.0", ("1.5.0", True)),
        ("1.4.0", "2.0.0", ("2.0.0", True)),
        ("1.4.0", "1.4.0-beta.1", ("1.4.0", False)),
        ("1.4.0", "invalid", ("1.4.0", False)),
        ("1.4.2", "1.4.1", ("1.4.2", False)),
    ],
)
def test_runtime_refresh_takes_stable_upgrades_and_flags_minors(
    current: str, latest: str, expected: tuple[str, bool]
) -> None:
    assert runtime_update(current, latest) == expected


def test_trivy_pin_lives_in_the_shared_scan_script(tmp_path: Path) -> None:
    script = tmp_path / TRIVY_SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text((ROOT / TRIVY_SCRIPT).read_text())

    assert update_trivy_pin(tmp_path, "999.0.0", "sha256:" + "b" * 64) is True
    assert f"aquasec/trivy:999.0.0@sha256:{'b' * 64}" in script.read_text()
    with pytest.raises(ValueError, match="digest"):
        update_trivy_pin(tmp_path, "999.0.1", "invalid")


NOW = datetime(2026, 12, 11, 17, 32, tzinfo=UTC)


def release(tag: str, published: str | None, *, draft: bool = False, pre: bool = False):
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": pre,
        "published_at": published,
    }


@pytest.mark.parametrize(
    ("releases", "prefix", "expected"),
    [
        pytest.param(
            [
                release("0.13.14", "2026-12-10T15:16:26Z"),
                release("0.13.13", "2026-12-04T15:28:05Z"),
            ],
            "",
            "0.13.13",
            id="newest-too-young",
        ),
        pytest.param(
            [release("v1.0.0", "2026-12-04T17:32:00Z")],
            "v",
            "1.0.0",
            id="exactly-a-week",
        ),
        pytest.param(
            [
                release("bun-v1.4.5", "2026-11-01T00:00:00Z"),
                release("bun-v1.4.4", "2026-10-01T00:00:00Z"),
            ],
            "bun-v",
            "1.4.5",
            id="prefix",
        ),
        pytest.param(
            [
                release("v0.76.3", "2026-12-02T00:00:00Z"),
                release("v0.77.0", "2026-12-01T00:00:00Z"),
            ],
            "v",
            "0.77.0",
            id="backport-listed-first",
        ),
        pytest.param(
            [
                release("v2.0.0", "2026-11-01T00:00:00Z", pre=True),
                release("v1.9.0", "2026-11-01T00:00:00Z", draft=True),
                release("canary", "2026-11-01T00:00:00Z"),
                release("v1.8.0-rc.1", "2026-11-01T00:00:00Z"),
                release("v1.7.0", None),
                release("v1.6.0", "2026-11-01T00:00:00Z"),
            ],
            "v",
            "1.6.0",
            id="unstable-skipped",
        ),
    ],
)
def test_runtime_pins_take_the_newest_stable_release_public_for_a_week(
    releases: list, prefix: str, expected: str
) -> None:
    assert settled_release(releases, prefix, NOW) == expected


def test_runtime_refresh_fails_without_a_settled_release() -> None:
    with pytest.raises(SystemExit, match="public for a week"):
        settled_release([release("0.13.14", "2026-12-10T15:16:26Z")], "", NOW)
