"""Releases deploy whatever is not confirmed to run yet (#144).

Every scenario runs scripts/rollout.py against a real Git repository and a local
server that plays GitHub's deployments API, Coolify and the public site.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import rollout
from public_data import data_revision


REPO = "/repos/test/events"


@dataclass
class World:
    """GitHub, Coolify and the site, as one server on localhost."""

    root: Path
    monkeypatch: pytest.MonkeyPatch
    url: str = ""
    deployments: list[dict] = field(default_factory=list)
    statuses: dict[int, list[dict]] = field(default_factory=dict)
    # What each webhook does, and how Coolify answers a question about it.
    webhook: tuple[int, object] = (
        200,
        {"deployments": [{"resource_uuid": "app", "deployment_uuid": "dep-1"}]},
    )
    coolify: tuple[int, object] = (200, {"status": "finished"})
    served: dict[str, str] = field(default_factory=dict)
    receipt: dict | None = None
    latest_digest: str = "sha256:new"

    def answer(self, method: str, raw: str, payload: dict) -> tuple[int, object]:
        parts = urlsplit(raw)
        path = parts.path
        if path == "/hook":
            return self.webhook
        if path.startswith("/api/v1/deployments/"):
            return self.coolify
        if path == "/release.json":
            return 200, {"release": self.served.get("release", "old")}
        if path == "/":
            return 200, (
                f'<meta name="data-revision" content="{self.served.get("data", "")}">'
            )
        if path == f"{REPO}/git/ref/scraper/last-run" and self.receipt:
            return 200, {"object": {"sha": "e" * 40}}
        if path == f"{REPO}/contents/receipt.json" and self.receipt:
            return 200, self.receipt
        if path == f"{REPO}/deployments" and method == "POST":
            new = {"id": len(self.deployments) + 1, "sha": payload["ref"], **payload}
            self.deployments.insert(0, new)
            self.statuses[new["id"]] = []
            return 201, new
        if path == f"{REPO}/deployments":
            environment = parse_qs(parts.query)["environment"][0]
            return 200, [
                item for item in self.deployments if item["environment"] == environment
            ]
        if path.startswith(f"{REPO}/deployments/"):
            states = self.statuses[int(path.split("/")[-2])]
            if method == "POST":
                states.insert(0, payload)
            return 200, states
        return 404, {"message": "Not Found"}

    # One release, driven through the same commands as deploy.yml.

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def push(self, path: str, content: str) -> str:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", path)
        return self.git("rev-parse", "HEAD")

    def command(self, *argv: str, **env: str) -> tuple[int, dict[str, str]]:
        outputs = self.root.parent / "outputs"
        outputs.write_text("", encoding="utf-8")
        with self.monkeypatch.context() as patch:
            patch.chdir(self.root)
            for key, value in {
                "GITHUB_API_URL": self.url,
                "GITHUB_REPOSITORY": "test/events",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "1",
                "GITHUB_SHA": self.git("rev-parse", "HEAD"),
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_OUTPUT": str(outputs),
                "GITHUB_STEP_SUMMARY": str(self.root.parent / "summary"),
                "GH_TOKEN": "token",
                "COOLIFY_TOKEN": "token",
                "COOLIFY_WEBHOOK": f"{self.url}/hook?uuid=app",
                "SITE": self.url,
                "IMAGE": "ghcr.io/test/events/backend",
                "CONFIRM_SECONDS": "0",
                "POLL_SECONDS": "0",
                **env,
            }.items():
                patch.setenv(key, value)
            code = rollout.main(list(argv))
        lines = outputs.read_text(encoding="utf-8").splitlines()
        return code, dict(line.split("=", 1) for line in lines)

    def plan(self, **env: str) -> set[str]:
        code, outputs = self.command("plan", **env)
        assert code == 0
        assert outputs["data_revision"] == data_revision(self.root / "web/output")
        return {name for name in rollout.COMPONENTS if outputs[name] == "true"}

    def deploy(self, component: str, *, runs: bool = True) -> int:
        """Record, request and confirm the current commit; `runs` is reality."""
        marker = f"{self.git('rev-parse', 'HEAD')}-{len(self.deployments)}"
        env = {"RELEASE": marker, "DIGEST": "sha256:new"}
        _, recorded = self.command("record", component, **env)
        env["ROLLOUT"] = recorded["rollout"]
        code, requested = self.command("request", component, **env)
        if code:
            return code
        if component == "frontend" and runs:
            self.served = {
                "release": marker,
                "data": data_revision(self.root / "web/output"),
            }
        if component == "backend" and not runs:
            self.coolify = (200, {"status": "failed"})
        env["COOLIFY_DEPLOYMENT"] = requested["coolify"]
        env["DATA_REVISION"] = data_revision(self.root / "web/output")
        return self.command("confirm", component, **env)[0]

    def state(self, component: str) -> list[str]:
        """The current state of each rollout, newest first."""
        return [
            (self.statuses[item["id"]] or [{"state": "built"}])[0]["state"]
            for item in self.deployments
            if item["environment"] == f"rollout-{component}"
        ]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    root = tmp_path / "repo"
    root.mkdir()
    world = World(root, monkeypatch)

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length)) if length else {}
            status, body = world.answer(self.command, self.path, payload)
            raw = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _handle

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    world.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()

    # The registry's answer for the tag Coolify pulls.
    run = subprocess.run

    def fake_docker(args: list[str], **kwargs: object) -> object:
        if args[0] == "docker":
            return subprocess.CompletedProcess(args, 0, f"{world.latest_digest}\n", "")
        return run(args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(rollout.subprocess, "run", fake_docker)
    world.git("init", "-q", "-b", "master")
    (root / "src").mkdir()
    (root / "src/app.py").write_text("one")
    world.push("web/output/web_events.json", '{"occasions": []}')
    try:
        yield world
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def released(world: World) -> World:
    """Both components run the current commit, confirmed."""
    assert world.plan() == {"backend", "frontend"}
    assert world.deploy("backend") == 0
    assert world.deploy("frontend") == 0
    assert world.plan() == set()
    return world


def test_backend_push_superseded_by_a_data_push_deploys_both(released: World) -> None:
    released.push("src/app.py", "two")  # its Deploy run is cancelled
    released.push("web/output/web_events.json", '{"occasions": [], "n": 2}')

    assert released.plan() == {"backend", "frontend"}


def test_a_failed_frontend_advances_only_the_backend(released: World) -> None:
    released.push("src/app.py", "two")
    released.push("web/page.astro", "two")
    assert released.deploy("backend") == 0
    assert released.deploy("frontend", runs=False) == 1

    assert released.state("backend") == ["success", "success"]
    assert released.state("frontend") == ["failure", "success"]
    assert released.plan() == {"frontend"}


def test_a_docs_push_does_not_hide_pending_changes(released: World) -> None:
    released.push("src/app.py", "two")
    released.push("README.md", "docs")
    assert released.plan() == {"backend"}

    assert released.deploy("backend") == 0
    released.push("README.md", "more docs")
    assert released.plan() == set()


def test_a_failed_backend_rollout_keeps_the_previous_baseline(released: World) -> None:
    released.push("src/app.py", "two")
    assert released.deploy("backend", runs=False) == 1
    # Back to the confirmed content: the failed release may still be running.
    released.push("src/app.py", "one")

    assert released.plan() == {"backend"}


def test_the_old_image_cannot_confirm_a_code_only_frontend_release(
    released: World,
) -> None:
    before = released.served["data"]
    released.push("web/page.astro", "code only")
    assert released.deploy("frontend", runs=False) == 1

    assert data_revision(released.root / "web/output") == before
    assert released.state("frontend")[0] == "failure"
    description = released.statuses[released.deployments[0]["id"]][0]["description"]
    assert "the site serves release" in description


def test_the_right_image_with_other_data_is_not_confirmed(released: World) -> None:
    released.push("web/page.astro", "two")
    released.command("record", "frontend", RELEASE="new", DIGEST="sha256:new")
    released.served["release"] = "new"
    env = {"RELEASE": "new", "ROLLOUT": "3", "DATA_REVISION": "f" * 64}

    assert released.command("confirm", "frontend", **env)[0] == 1


def test_a_cancelled_run_leaves_its_request_open(released: World) -> None:
    released.push("web/page.astro", "two")
    _, out = released.command("record", "frontend", RELEASE="new", DIGEST="sha256:n")
    assert released.state("frontend")[0] == "built"
    released.command("request", "frontend", ROLLOUT=out["rollout"])

    assert released.state("frontend")[0] == "in_progress"
    assert released.plan() == {"frontend"}


def test_a_moved_tag_or_a_refused_webhook_is_a_failure(released: World) -> None:
    released.push("src/app.py", "two")
    released.latest_digest = "sha256:other"
    assert released.deploy("backend") == 1
    released.latest_digest = "sha256:new"
    released.webhook = (500, {})
    assert released.deploy("backend") == 1

    assert released.state("backend") == ["failure", "failure", "success"]


@pytest.mark.parametrize("blind", ["token", "webhook"])
def test_an_unverifiable_backend_is_never_called_confirmed(
    released: World, blind: str
) -> None:
    released.push("src/app.py", "two")
    if blind == "token":
        released.coolify = (403, {"message": "Missing required permissions: read"})
    else:
        released.webhook = (200, {"message": "queued"})
    assert released.deploy("backend") == 0
    assert released.state("backend") == ["pending", "success"]

    # A data push must not restart the scraper's container over it...
    released.push("web/output/web_events.json", '{"occasions": [], "n": 2}')
    assert released.plan() == {"frontend"}
    # ...an older release that reports in proves nothing...
    released.receipt = {"release": "older"}
    released.plan()
    assert released.state("backend")[0] == "pending"
    # ...and the scraper reporting this very release does.
    released.receipt = {"release": released.deployments[0]["payload"]["marker"]}
    released.plan()
    assert released.state("backend")[0] == "success"
    # New backend work is selected in either case.
    released.push("src/app.py", "three")
    assert "backend" in released.plan()


def test_an_unrelated_history_means_a_full_build(released: World) -> None:
    released.git("checkout", "-q", "--orphan", "rewritten")
    released.push("src/app.py", "one")

    assert released.plan() == {"backend", "frontend"}


@pytest.mark.parametrize("name", ["check_freshness", "public_data", "rollout"])
def test_the_runner_can_parse_what_it_runs(name: str) -> None:
    """Workflows start these with ubuntu-latest's Python 3.12, not the project's."""
    source = Path(rollout.__file__).with_name(f"{name}.py").read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 12))


def test_a_manual_release_deploys_exactly_what_was_chosen(
    released: World, capsys: pytest.CaptureFixture[str]
) -> None:
    released.push("src/app.py", "two")
    manual = {"GITHUB_EVENT_NAME": "workflow_dispatch"}

    chosen = {"DEPLOY_BACKEND": "false", "DEPLOY_FRONTEND": "true"}
    assert released.plan(**manual, **chosen) == {"frontend"}
    assert "::warning::backend is left out" in capsys.readouterr().out
    # Leaving it out does not make it disappear.
    assert released.plan() == {"backend"}


def test_the_image_scan_compares_with_what_is_confirmed_to_run(
    released: World,
) -> None:
    """A release whose scan blocked it leaves no rollout; a data push ships it."""
    running = released.git("rev-parse", "HEAD")
    released.push("src/app.py", "two")
    released.push("web/output/web_events.json", '{"occasions": [], "n": 2}')

    _, outputs = released.command("plan")

    assert outputs["backend"] == outputs["frontend"] == "true"
    assert outputs["backend_base"] == outputs["frontend_base"] == running


def test_the_scan_base_advances_with_each_confirmed_data_release(
    released: World,
) -> None:
    data = released.push("web/output/web_events.json", '{"occasions": [], "n": 2}')
    assert released.deploy("frontend") == 0
    released.push("web/output/web_events.json", '{"occasions": [], "n": 3}')
    # Requested but never confirmed: it says nothing about what passed and ran.
    assert released.deploy("frontend", runs=False) == 1

    _, outputs = released.command("plan")

    assert outputs["frontend_base"] == data


def test_nothing_confirmed_gives_the_image_scan_no_base(world: World) -> None:
    _, outputs = world.command("plan")

    assert outputs["backend_base"] == outputs["frontend_base"] == ""
