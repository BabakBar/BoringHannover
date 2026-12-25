"""The receipt a production run leaves, and the check that reads it (#135)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from boringhannover import main
from boringhannover.github_sync import Publication
from boringhannover.source_outcomes import SourceOutcome


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_freshness as check
from public_data import data_revision


if TYPE_CHECKING:
    from conftest import LocalGitHub, LocalSite


# ---------------------------------------------------------------- the scraper


@pytest.fixture
def scraper(
    monkeypatch: pytest.MonkeyPatch, local_github: LocalGitHub, tmp_path: Path
) -> dict[str, object]:
    """A run whose steps are stubbed; receipts are real commits."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BORINGHANNOVER_RELEASE", "release-1")
    steps: dict[str, object] = {
        "events": {
            "movies_this_week": [],
            "big_events_radar": [],
            "city_occasions": [],
            "source_outcomes": [
                SourceOutcome("venue", "fetch", "success", 1, "complete")
            ],
        },
        "publication": Publication(True, [], True, "a" * 40),
    }

    def fetch(**_: object) -> object:
        # The run is visible before it does anything that could hang.
        steps["during"] = local_github.receipt()
        if isinstance(steps["events"], Exception):
            raise steps["events"]
        return steps["events"]

    monkeypatch.setattr(main, "fetch_all_events", fetch)
    monkeypatch.setattr(main, "publication_refusal", lambda _: steps.get("refusal"))
    monkeypatch.setattr(main, "export_run", lambda *_a, **_k: None)
    monkeypatch.setattr(
        main, "publish_web_data", lambda *_a, **_k: steps["publication"]
    )
    monkeypatch.setattr(main, "backup_run", lambda _: steps.get("backup", True))
    return steps


def test_a_run_is_recorded_when_it_starts_and_when_it_ends(
    scraper: dict[str, object], local_github: LocalGitHub
) -> None:
    head = local_github.head()
    assert main.run()

    during, after = scraper["during"], local_github.receipt()
    assert (during["status"], during["release"]) == ("running", "release-1")  # type: ignore[index]
    assert after["status"] == "succeeded"
    assert after["release"] == "release-1"
    assert after["revision"] == "a" * 40
    assert after["observedAt"]
    assert after["contentChangedAt"]
    # No commit on master, so no build and no deployment.
    assert local_github.head() == head


def test_an_unchanged_run_advances_only_the_observation(
    scraper: dict[str, object], local_github: LocalGitHub
) -> None:
    assert main.run()
    first = local_github.receipt()
    scraper["publication"] = Publication(True, [], False, "a" * 40)
    assert main.run()

    # The next run shows the previous facts until it has its own.
    assert scraper["during"]["contentChangedAt"] == first["contentChangedAt"]  # type: ignore[index]
    second = local_github.receipt()
    assert second["contentChangedAt"] == first["contentChangedAt"]
    assert second["observedAt"] >= first["observedAt"]
    assert second["startedAt"] >= first["startedAt"]


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"events": RuntimeError("secret-token")}, "stopped by an unexpected error"),
        ({"refusal": "no movies"}, "sources were not read completely"),
        ({"publication": Publication(False, [])}, "the data was not published"),
        ({"backup": False}, "published, but the backup failed"),
        (
            {"publication": Publication(True, ["test:x"], True, "a" * 40)},
            "published, but occasions were held at their previous record",
        ),
    ],
)
def test_a_failed_run_names_its_reason_in_fixed_words(
    change: dict[str, object],
    problem: str,
    scraper: dict[str, object],
    local_github: LocalGitHub,
) -> None:
    scraper.update(change)
    assert main.run() is False

    receipt = local_github.receipt()
    assert (receipt["status"], receipt["problem"]) == ("failed", problem)
    assert "secret-token" not in json.dumps(receipt)


def test_a_receipt_that_cannot_be_written_does_not_fail_the_run(
    scraper: dict[str, object],
    local_github: LocalGitHub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse() -> int:
        local_github.before["POST", "/repos/test/events/git/trees"] = refuse
        return 403

    refuse()
    local_github.receipt = lambda: {}  # type: ignore[method-assign]
    assert main.run() is True
    assert caplog.text.count("Could not write the run receipt") == 2


def test_a_local_run_leaves_no_receipt(
    scraper: dict[str, object], local_github: LocalGitHub
) -> None:
    local_github.receipt = lambda: {}  # type: ignore[method-assign]
    assert main.run(local=True)
    assert local_github.requests == []


# ------------------------------------------------------------------ the check

# Tuesday 22 December 2026, after the 09:00 UTC run and its grace.
NOW = datetime(2026, 12, 22, 13, 17, tzinfo=UTC)
RUN = datetime(2026, 12, 22, 9, 0, 20, tzinfo=UTC)


def _receipt(started: datetime = RUN, **fields: object) -> dict[str, object]:
    return {
        "version": 1,
        "status": "succeeded",
        "startedAt": started.isoformat(),
        "observedAt": started.isoformat(),
        **fields,
    }


@pytest.mark.parametrize(
    ("now", "due"),
    [
        ("2026-12-22T11:59", "2026-12-20T18:00"),  # still within Tuesday's grace
        ("2026-12-22T12:00", "2026-12-22T09:00"),
        ("2026-12-25T13:17", "2026-12-25T09:00"),
        ("2026-12-27T13:17", "2026-12-25T09:00"),
        ("2026-12-27T22:17", "2026-12-27T18:00"),
        ("2026-12-28T00:30", "2026-12-27T18:00"),
    ],
)
def test_the_last_due_run_follows_the_schedule(now: str, due: str) -> None:
    assert check.last_due(datetime.fromisoformat(f"{now}+00:00")) == (
        datetime.fromisoformat(f"{due}+00:00")
    )


@pytest.mark.parametrize(
    ("receipt", "level", "code"),
    [
        (_receipt(), "notice", "healthy"),
        # The export keeps its old timestamp when nothing changed.
        (_receipt(contentChangedAt="2026-12-15T10:00:00+01:00"), "notice", "healthy"),
        (_receipt(status="failed", problem="x"), "error", "failed"),
        (_receipt(status="running"), "error", "hung"),
        (_receipt(NOW - timedelta(minutes=5), status="running"), "notice", "running"),
        (_receipt(RUN - timedelta(days=2)), "error", "missed"),
        (_receipt(status="odd"), "error", "receipt"),
        (None, "error", "missed"),
    ],
)
def test_the_run_receipt_tells_the_cases_apart(
    receipt: dict[str, object] | None, level: str, code: str
) -> None:
    content = NOW - timedelta(days=5)
    finding = check.check_run(receipt, content=content, now=NOW)

    assert (finding.level, finding.code) == (level, code)


def test_new_data_without_a_receipt_is_only_a_warning() -> None:
    """Between this release and the first run that writes one."""
    finding = check.check_run(None, content=RUN, now=NOW)
    assert (finding.level, finding.code) == ("warning", "no-receipt")


@pytest.mark.parametrize(
    ("served", "minutes", "level", "code"),
    [
        ("new", 600, "notice", "current"),
        ("old", 30, "notice", "releasing"),
        ("old", 600, "error", "stale"),
        (None, 30, "error", "unreachable"),
    ],
)
def test_the_site_must_serve_the_data_on_master(
    served: str | None, minutes: int, level: str, code: str
) -> None:
    finding = check.check_site(
        served, "new", committed=NOW - timedelta(minutes=minutes), now=NOW
    )
    assert (finding.level, finding.code) == (level, code)


@pytest.mark.parametrize(
    ("days", "code"), [(7, None), (8, "ageing"), (10, "ageing"), (11, "undeployable")]
)
def test_ageing_data_is_reported_before_deploy_refuses_it(
    days: int, code: str | None
) -> None:
    finding = check.check_age(NOW - timedelta(days=days), NOW)
    assert (finding.code if finding else None) == code


@pytest.mark.parametrize("served", ["current", "stale"])
def test_the_whole_check_against_a_server(
    served: str,
    local_site: LocalSite,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime.now(UTC)
    data = tmp_path / "web/output"
    data.mkdir(parents=True)
    manifest = {"meta": {"updatedAtISO": now.isoformat()}, "occasions": []}
    (data / "web_events.json").write_text(json.dumps(manifest), encoding="utf-8")
    committed = (now - timedelta(hours=5)).isoformat()
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"],
    ):
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            env={"PATH": "/usr/bin:/bin", "GIT_COMMITTER_DATE": committed},
        )
    revision = data_revision(data) if served == "current" else "0" * 64
    # The first answer is a blip, which a retry absorbs.
    local_site.once["/"] = [(503, "")]
    local_site.pages |= {
        "/": (200, f'<meta name="data-revision" content="{revision}">'),
        "/repos/test/events/git/ref/scraper/last-run": (
            200,
            json.dumps({"object": {"sha": "e" * 40}}),
        ),
        f"/repos/test/events/contents/receipt.json?ref={'e' * 40}": (
            200,
            json.dumps(
                _receipt(
                    now - timedelta(minutes=30),
                    degraded=[
                        {
                            "source": "lux",
                            "state": "partial",
                            "since": (now - timedelta(minutes=30)).isoformat(),
                        }
                    ],
                )
            ),
        ),
    }
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "GITHUB_API_URL": local_site.url,
        "GITHUB_REPOSITORY": "test/events",
        "GH_TOKEN": "token",
        "SITE": local_site.url,
        "RETRY_SECONDS": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert check.main() == (0 if served == "current" else 1)
    out = capsys.readouterr().out
    assert "::notice title=healthy::" in out
    assert f"title={served}::" in out
    assert "::warning title=degraded::lux has been partial since" in out


@pytest.mark.parametrize(
    ("fields", "levels"),
    [
        pytest.param({}, [], id="receipt-without-the-field"),
        pytest.param({"degraded": []}, [], id="all-read"),
        pytest.param(timedelta(0), ["warning"], id="newly-degraded"),
        pytest.param(timedelta(days=3), ["warning"], id="three-days"),
        pytest.param(timedelta(days=3, seconds=1), ["error"], id="over-three-days"),
    ],
)
def test_a_degraded_source_warns_and_then_fails_the_check(
    fields: dict[str, object] | timedelta, levels: list[str]
) -> None:
    if isinstance(fields, timedelta):
        since = (NOW - fields).isoformat()
        fields = {"degraded": [{"source": "lux", "state": "failed", "since": since}]}

    findings = check.check_sources(_receipt(**fields), now=NOW)

    assert [finding.level for finding in findings] == levels
    assert all("lux has been failed since" in item.message for item in findings)
    assert check.check_sources(None, now=NOW) == []
