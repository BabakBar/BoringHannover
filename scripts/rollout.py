"""Decide what a release has to deploy, and record whether it really runs.

Each component keeps its own history as GitHub Deployments in the environment
`rollout-backend` or `rollout-frontend`. A rollout moves through:

- created without a status: built, scanned and recorded;
- in_progress: Coolify was asked to deploy it;
- success: confirmed, the intended artifact answers for itself;
- pending: Coolify accepted it, but nothing could confirm it yet;
- failure: it did not become the running artifact in time.

A component is selected when its files changed since its last confirmed rollout,
so a push that was cancelled, superseded or failed stays visible to the next one.

    rollout.py plan                       select components for this commit
    rollout.py record <component>         a scanned image exists
    rollout.py request <component>        ask Coolify to deploy it
    rollout.py confirm <component>        wait until it runs, or fail

Standard library only, and no syntax newer than Python 3.12: the deploy job runs it
with the runner's own interpreter.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from public_data import data_revision


COMPONENTS: dict[str, tuple[str, ...]] = {
    "backend": ("src", "Dockerfile", "pyproject.toml", "uv.lock", ".dockerignore"),
    "frontend": ("web", "Dockerfile.web", "nginx.conf", "nginx", ".dockerignore"),
}
# A constant, because the runner's Python needs the parentheses that ruff removes.
UNREADABLE_ANSWER = (ValueError, LookupError, TypeError)
CONFIRM_SECONDS = 600
POLL_SECONDS = 10


class RolloutError(Exception):
    """The rollout cannot be confirmed; the previous baseline stays."""


def request_json(
    url: str,
    *,
    token: str = "",
    method: str = "GET",
    payload: dict[str, object] | None = None,
    accept: str = "application/json",
) -> Any:
    headers = {"Accept": accept, "User-Agent": "boringhannover-deploy"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    with urlopen(
        Request(url, data=data, headers=headers, method=method), timeout=30
    ) as response:
        body = response.read()
    return json.loads(body) if body else None


def get_text(url: str) -> str:
    headers = {"User-Agent": "boringhannover-deploy", "Cache-Control": "no-cache"}
    with urlopen(Request(url, headers=headers), timeout=30) as response:
        return response.read().decode("utf-8", "replace")


@dataclass
class Rollout:
    id: int
    sha: str
    marker: str
    digest: str
    states: list[str] = field(default_factory=list)

    @property
    def confirmed(self) -> bool:
        return "success" in self.states

    @property
    def requested(self) -> bool:
        return bool(self.states)

    @property
    def unverified(self) -> bool:
        return self.states[:1] == ["pending"]


class History:
    """One component's rollouts, newest first."""

    def __init__(self, component: str) -> None:
        self.component = component
        api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
        self.url = f"{api}/repos/{os.environ['GITHUB_REPOSITORY']}"
        self.token = os.environ["GH_TOKEN"]

    def rollouts(self) -> list[Rollout]:
        """Return the newest rollouts back to the last confirmed one."""
        found: list[Rollout] = []
        listed = request_json(
            f"{self.url}/deployments?environment=rollout-{self.component}&per_page=100",
            token=self.token,
        )
        for item in listed:
            statuses = request_json(
                f"{self.url}/deployments/{item['id']}/statuses?per_page=100",
                token=self.token,
            )
            payload = item.get("payload") or {}
            if isinstance(payload, str):
                payload = json.loads(payload)
            found.append(
                Rollout(
                    item["id"],
                    item["sha"],
                    str(payload.get("marker", "")),
                    str(payload.get("digest", "")),
                    [status["state"] for status in statuses],
                )
            )
            if found[-1].confirmed:
                break
        return found

    def create(self, sha: str, marker: str, digest: str) -> int:
        created = request_json(
            f"{self.url}/deployments",
            token=self.token,
            method="POST",
            payload={
                "ref": sha,
                "environment": f"rollout-{self.component}",
                "description": f"{self.component} image built and scanned",
                "auto_merge": False,
                # wait-for-ci.sh owns the CI gate, including which jobs count.
                "required_contexts": [],
                "payload": {"marker": marker, "digest": digest},
            },
        )
        return created["id"]

    def set_state(self, rollout: int, state: str, description: str) -> None:
        run = "{GITHUB_SERVER_URL}/{GITHUB_REPOSITORY}/actions/runs/{GITHUB_RUN_ID}"
        request_json(
            f"{self.url}/deployments/{rollout}/statuses",
            token=self.token,
            method="POST",
            payload={
                "state": state,
                "description": description[:140],
                "log_url": run.format_map(os.environ),
                "auto_inactive": False,
            },
        )


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def changed_since(base: str, head: str, component: str) -> bool | None:
    """Whether the component's files differ; None when Git cannot tell."""
    if git("merge-base", "--is-ancestor", base, head).returncode != 0:
        return None
    result = git("diff", "--quiet", base, head, "--", *COMPONENTS[component])
    return {0: False, 1: True}.get(result.returncode)


def select(component: str, head: str, rollouts: list[Rollout]) -> tuple[bool, str]:
    """Return whether to deploy the component for `head`, and why."""
    confirmed = next((item for item in rollouts if item.confirmed), None)
    latest = next((item for item in rollouts if item.requested), None)
    if latest is not None and latest is not confirmed:
        # Something newer than the baseline may be running, so comparing with
        # the baseline alone could miss a revert.
        if latest.unverified and changed_since(latest.sha, head, component) is False:
            return False, f"unchanged since {latest.sha[:7]}, which is unconfirmed"
        return True, f"the rollout of {latest.sha[:7]} was not confirmed"
    if confirmed is None:
        return True, "no confirmed rollout yet"
    changed = changed_since(confirmed.sha, head, component)
    if changed is None:
        return True, f"cannot compare with {confirmed.sha[:7]}"
    if changed:
        return True, f"changed since {confirmed.sha[:7]}"
    return False, f"unchanged since {confirmed.sha[:7]}"


def scraper_receipt() -> dict[str, Any] | None:
    """Return the scraper's latest run receipt (src/boringhannover/run_receipt.py)."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    url, token = (
        f"{api}/repos/{os.environ['GITHUB_REPOSITORY']}",
        os.environ["GH_TOKEN"],
    )
    try:
        ref = request_json(f"{url}/git/ref/scraper/last-run", token=token)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    return request_json(
        f"{url}/contents/receipt.json?ref={ref['object']['sha']}",
        token=token,
        accept="application/vnd.github.raw+json",
    )


def output(**values: str) -> None:
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as file:
        file.write(lines)


def summarise(*lines: str) -> None:
    print("\n".join(lines))
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")


def plan() -> None:
    head = os.environ["GITHUB_SHA"]
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    lines = [
        "## Release plan",
        "",
        "| Component | Deploy | Why |",
        "| --- | --- | --- |",
    ]
    for component in COMPONENTS:
        history = History(component)
        rollouts = history.rollouts()
        latest = next((item for item in rollouts if item.requested), None)
        if (
            component == "backend"
            and latest is not None
            and latest.unverified
            and latest.marker
            and latest.marker == (scraper_receipt() or {}).get("release")
        ):
            history.set_state(
                latest.id, "success", "A scraper run reported this release"
            )
            latest.states.insert(0, "success")
        needed, reason = select(component, head, rollouts)
        chosen = needed
        if manual:
            chosen = os.environ.get(f"DEPLOY_{component.upper()}") == "true"
            if needed and not chosen:
                print(f"::warning::{component} is left out, but {reason}")
            reason = f"manual choice; {reason}"
        # What the image scan may compare with: a revision that passed it and ran.
        confirmed = next((item for item in rollouts if item.confirmed), None)
        output(
            **{
                component: str(chosen).lower(),
                f"{component}_base": confirmed.sha if confirmed else "",
            }
        )
        lines.append(f"| {component} | {'yes' if chosen else 'no'} | {reason} |")
    output(data_revision=data_revision())
    summarise(*lines)


def record(component: str) -> None:
    rollout = History(component).create(
        os.environ["GITHUB_SHA"], os.environ["RELEASE"], os.environ["DIGEST"]
    )
    output(rollout=str(rollout))
    print(f"{component}: built {os.environ['DIGEST']} as rollout {rollout}")


def request(component: str) -> None:
    history, rollout = History(component), int(os.environ["ROLLOUT"])
    # Before the webhook: a run cancelled right after it must not look unrequested.
    history.set_state(rollout, "in_progress", "Deployment requested from Coolify")
    try:
        answer = request_json(
            os.environ["COOLIFY_WEBHOOK"],
            token=os.environ["COOLIFY_TOKEN"],
            method="POST",
            payload={},
        )
        deployment = answer["deployments"][0]["deployment_uuid"]
    except (URLError, TimeoutError) as error:
        history.set_state(rollout, "failure", "Coolify did not accept the deployment")
        # The webhook address is a secret; an HTTP error carries only its status.
        reason = getattr(error, "code", type(error).__name__)
        raise RolloutError(f"Coolify webhook failed: {reason}") from None
    except UNREADABLE_ANSWER:
        deployment = ""
    if not re.fullmatch(r"[A-Za-z0-9-]+", str(deployment)):
        deployment = ""
    output(coolify=str(deployment))
    print(f"{component}: Coolify accepted deployment {deployment or '(no id)'}")


def wait_for(check: Callable[[], str | None]) -> None:
    """Poll until `check` finds nothing left to wait for."""
    deadline = time.monotonic() + float(
        os.environ.get("CONFIRM_SECONDS", CONFIRM_SECONDS)
    )
    while True:
        try:
            missing = check()
        except (URLError, TimeoutError, ValueError) as error:
            missing = f"no usable answer ({getattr(error, 'code', None) or error})"
        if missing is None:
            return
        if time.monotonic() >= deadline:
            raise RolloutError(missing)
        time.sleep(float(os.environ.get("POLL_SECONDS", POLL_SECONDS)))


def confirm_frontend() -> str:
    """The site itself must serve this build's marker and this commit's data."""
    site, marker = os.environ["SITE"].rstrip("/"), os.environ["RELEASE"]
    expected = os.environ["DATA_REVISION"]

    def check() -> str | None:
        served = json.loads(get_text(f"{site}/release.json"))
        release = served.get("release") if isinstance(served, dict) else None
        if release != marker:
            return f"the site serves release {release!r}, not {marker!r}"
        found = re.search(
            r'name="data-revision" content="([^"]*)"', get_text(f"{site}/")
        )
        revision = found[1] if found else None
        if revision != expected:
            return f"the site serves data {revision!r}, not {expected!r}"
        return None

    wait_for(check)
    return "The site serves this release and its data"


def confirm_backend() -> str | None:
    """Coolify must finish the deployment of the tag that names our digest.

    The backend has no public address. Without read access to Coolify nothing
    here can confirm it; the next scraper run reports its release instead.
    """
    deployment = os.environ.get("COOLIFY_DEPLOYMENT")
    if not deployment:
        return None
    webhook = urlsplit(os.environ["COOLIFY_WEBHOOK"])
    url = f"{webhook.scheme}://{webhook.netloc}/api/v1/deployments/{deployment}"
    readable = True

    def check() -> str | None:
        nonlocal readable
        try:
            answer = request_json(url, token=os.environ["COOLIFY_TOKEN"])
        except HTTPError as error:
            if error.code in (401, 403):
                readable = False
                return None
            raise
        status = answer.get("status") if isinstance(answer, dict) else None
        if status == "finished":
            return None
        if status in ("failed", "cancelled-by-user"):
            raise RolloutError(f"Coolify reports the deployment as {status}")
        return f"Coolify reports the deployment as {status!r}"

    wait_for(check)
    if not readable:
        return None
    image, digest = os.environ["IMAGE"], os.environ["DIGEST"]
    tag = subprocess.run(
        [
            *("docker", "buildx", "imagetools", "inspect", f"{image}:latest"),
            *("--format", "{{.Manifest.Digest}}"),
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if tag != digest:
        raise RolloutError(f"latest names {tag or 'nothing'}, not {digest}")
    return "Coolify finished deploying this digest"


def confirm(component: str) -> None:
    history, rollout = History(component), int(os.environ["ROLLOUT"])
    try:
        evidence = confirm_frontend() if component == "frontend" else confirm_backend()
    except RolloutError as error:
        history.set_state(rollout, "failure", f"Not confirmed: {error}")
        raise
    if evidence is None:
        history.set_state(rollout, "pending", "Accepted by Coolify; not verified")
        print(
            f"::warning::{component}: Coolify accepted the deployment, but "
            "COOLIFY_TOKEN cannot read its result. The next scraper run confirms it."
        )
        summarise(f"- **{component}:** requested, not confirmed")
        return
    history.set_state(rollout, "success", evidence)
    summarise(f"- **{component}:** confirmed. {evidence}")


def main(argv: list[str]) -> int:
    commands = {"record": record, "request": request, "confirm": confirm}
    try:
        if argv == ["plan"]:
            plan()
        elif len(argv) == 2 and argv[0] in commands and argv[1] in COMPONENTS:
            commands[argv[0]](argv[1])
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except RolloutError as error:
        print(f"::error::{' '.join(argv)}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
