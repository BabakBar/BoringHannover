from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup

from boringhannover.sources.festivals.hannover_christmas import (
    HannoverChristmasCalendarSource,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """The politeness delays protect real sites; against localhost they are dead time.

    Patching the clock, not each source's constant, also covers a new source.
    """
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)


@dataclass
class LocalSite:
    """A real HTTP server on localhost, so sources exercise their actual httpx code.

    Pages match on the full path first, then on the path without its query.
    `once` holds answers that a path (without its query) gives first, in order.
    Unregistered paths answer 404. Every requested path and User-Agent is
    recorded.
    """

    url: str
    pages: dict[str, tuple[int, str]] = field(default_factory=dict)
    once: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)
    user_agents: list[str] = field(default_factory=list)
    puts: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    put_statuses: dict[str, int] = field(default_factory=dict)
    # POST and PATCH answer from `replies` (default 404) and are recorded in order.
    writes: list[tuple[str, str, dict[str, object]]] = field(default_factory=list)
    replies: dict[str, tuple[int, str]] = field(default_factory=dict)


@pytest.fixture
def local_site() -> Iterator[LocalSite]:
    site = LocalSite(url="")

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            site.puts.append((self.path, payload))
            body = json.dumps({"commit": {"sha": "c" * 40}}).encode()
            self.send_response(site.put_statuses.get(self.path, 200))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _write(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            site.writes.append((self.command, self.path, payload))
            status, body = site.replies.get(self.path, (404, ""))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body.encode())))
            self.end_headers()
            self.wfile.write(body.encode())

        do_POST = _write
        do_PATCH = _write

        def do_GET(self) -> None:
            site.requests.append(self.path)
            site.user_agents.append(self.headers.get("User-Agent", ""))
            path = urlsplit(self.path).path
            if queued := site.once.get(path):
                status, body = queued.pop(0)
            else:
                status, body = site.pages.get(
                    self.path, site.pages.get(path, (404, ""))
                )
            payload = body.encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    site.url = f"http://127.0.0.1:{server.server_port}"
    # serve_forever polls every 0.5s by default, so shutdown() would block up
    # to that long per test.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield site
    finally:
        server.shutdown()
        server.server_close()


def serve_github_publication(
    site: LocalSite,
    files: dict[str, bytes],
    *,
    revision: str = "a" * 40,
    tree_sha: str = "b" * 40,
) -> None:
    site.pages["/repos/test/events"] = (200, json.dumps({"default_branch": "master"}))
    commit = (
        200,
        json.dumps(
            {
                "sha": revision,
                "commit": {"tree": {"sha": tree_sha}},
            }
        ),
    )
    site.pages["/repos/test/events/commits/master"] = commit
    site.pages[f"/repos/test/events/commits/{revision}"] = commit
    entries = []
    for path, raw in files.items():
        sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": sha})
        site.pages[f"/repos/test/events/contents/{path}"] = (
            200,
            json.dumps(
                {
                    "type": "file",
                    "encoding": "base64",
                    "size": len(raw),
                    "sha": sha,
                    "content": base64.b64encode(raw).decode(),
                }
            ),
        )
    site.pages[f"/repos/test/events/git/trees/{tree_sha}"] = (
        200,
        json.dumps({"sha": tree_sha, "truncated": False, "tree": entries}),
    )


GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


@dataclass
class LocalGitHub:
    """GitHub's repository, contents and Git database API for `test/events`,
    served from a real bare Git repository on localhost.

    Blobs, trees, commits and ref updates are real Git objects, so a test can
    inspect exactly what a writer committed. `before` holds one-shot hooks
    keyed by (method, path) that run before the request: a hook that returns
    a status answers with it instead. `lose` holds one-shot statuses that
    answer after a write has been applied, like a response lost in transit.
    """

    url: str
    git_dir: Path
    requests: list[tuple[str, str]] = field(default_factory=list)
    before: dict[tuple[str, str], Callable[[], int | None]] = field(
        default_factory=dict
    )
    lose: dict[tuple[str, str], int] = field(default_factory=dict)

    def git(
        self,
        *args: str,
        stdin: bytes = b"",
        index: Path | None = None,
        identity: dict[str, str] = GIT_IDENTITY,
    ) -> str:
        env = {**os.environ, **identity, "GIT_DIR": str(self.git_dir)}
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        return subprocess.run(
            ["git", *args], input=stdin, env=env, capture_output=True, check=True
        ).stdout.decode()

    def commit(self, files: dict[str, bytes | None], message: str = "seed") -> str:
        """Commit directly on master, as another writer would; None deletes."""
        index = self.git_dir / "writer-index"
        index.unlink(missing_ok=True)
        head = self.head()
        if head:
            self.git("read-tree", head, index=index)
        for path, raw in files.items():
            if raw is None:
                self.remove(path, index)
                continue
            sha = self.git("hash-object", "-w", "--stdin", stdin=raw).strip()
            self.git(
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{sha},{path}",
                index=index,
            )
        tree = self.git("write-tree", index=index).strip()
        parents = ["-p", head] if head else []
        sha = self.git("commit-tree", tree, *parents, "-m", message).strip()
        self.git("update-ref", "refs/heads/master", sha)
        return sha

    def remove(self, path: str, index: Path) -> None:
        # Mode 0 removes the entry; --force-remove needs a work tree.
        self.git(
            "update-index",
            "--index-info",
            stdin=f"0 {'0' * 40}\t{path}\n".encode(),
            index=index,
        )

    def head(self) -> str:
        try:
            return self.git("rev-parse", "--verify", "-q", "master").strip()
        except subprocess.CalledProcessError:
            return ""

    def files(self, ref: str = "master") -> dict[str, bytes]:
        paths = self.git("ls-tree", "-r", "--name-only", ref).splitlines()
        env = {**os.environ, "GIT_DIR": str(self.git_dir)}
        return {
            path: subprocess.run(
                ["git", "cat-file", "blob", f"{ref}:{path}"],
                env=env,
                capture_output=True,
                check=True,
            ).stdout
            for path in paths
        }

    def history(self) -> list[tuple[str, list[str], str]]:
        """(commit, parents, subject) on master's first parent, newest first."""
        rows = self.git("log", "--first-parent", "--format=%H %P%x09%s", "master")
        return [
            (ids.split()[0], ids.split()[1:], subject)
            for ids, subject in (line.split("\t", 1) for line in rows.splitlines())
        ]

    def receipt(self) -> dict[str, object]:
        """The scraper's run receipt, the only file on its own ref."""
        files = self.files("refs/scraper/last-run")
        assert list(files) == ["receipt.json"]
        return json.loads(files["receipt.json"])

    def changed_paths(self, commit: str) -> list[str]:
        return self.git(
            "diff-tree", "--no-commit-id", "-r", "--name-only", commit
        ).splitlines()


@pytest.fixture
def local_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[LocalGitHub]:
    """A fresh repository with one unrelated file, wired as the sync target."""
    from boringhannover import github_sync

    git_dir = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "master", str(git_dir)], check=True
    )
    github = LocalGitHub(url="", git_dir=git_dir)
    github.commit({"README.md": b"# events\n"})

    def resolve(ref: str) -> str:
        return github.git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    def tree_listing(tree: str) -> dict[str, object]:
        entries = []
        for line in github.git("ls-tree", "-r", "-t", "--full-tree", tree).splitlines():
            info, path = line.split("\t", 1)
            mode, kind, sha = info.split()
            entries.append({"path": path, "mode": mode, "type": kind, "sha": sha})
        return {"sha": tree, "truncated": False, "tree": entries}

    def blob(sha: str) -> dict[str, object]:
        raw = subprocess.run(
            ["git", "cat-file", "blob", sha],
            env={**os.environ, "GIT_DIR": str(git_dir)},
            capture_output=True,
            check=True,
        ).stdout
        encoded = base64.b64encode(raw).decode()
        # GitHub wraps base64 content in lines of 60 characters.
        content = "\n".join(encoded[i : i + 60] for i in range(0, len(encoded), 60))
        return {"sha": sha, "size": len(raw), "encoding": "base64", "content": content}

    def get(path: str, query: str) -> tuple[int, object]:
        prefix = "/repos/test/events"
        if path == prefix:
            return 200, {"default_branch": "master"}
        rest = path.removeprefix(prefix)
        if rest.startswith("/commits/"):
            sha = resolve(rest.removeprefix("/commits/"))
            ids = github.git("rev-list", "--parents", "-n", "1", sha).split()
            tree = github.git("rev-parse", f"{sha}^{{tree}}").strip()
            return 200, {
                "sha": sha,
                "commit": {"tree": {"sha": tree}},
                "parents": [{"sha": parent} for parent in ids[1:]],
            }
        if rest.startswith("/git/trees/"):
            return 200, tree_listing(rest.removeprefix("/git/trees/"))
        if rest.startswith("/git/blobs/"):
            return 200, blob(rest.removeprefix("/git/blobs/"))
        if rest.startswith("/git/ref/"):
            try:
                sha = resolve(rest.replace("/git/ref/", "refs/", 1))
            except subprocess.CalledProcessError:
                return 404, {"message": "Not Found"}
            return 200, {"object": {"sha": sha}}
        if rest.startswith("/contents/"):
            ref = dict(part.split("=", 1) for part in query.split("&") if part)
            target = f"{ref.get('ref', 'master')}:{rest.removeprefix('/contents/')}"
            try:
                sha = github.git("rev-parse", "--verify", target).strip()
            except subprocess.CalledProcessError:
                return 404, {"message": "Not Found"}
            return 200, {**blob(sha), "type": "file"}
        return 404, {"message": "Not Found"}

    def write(method: str, path: str, payload: dict) -> tuple[int, object]:
        rest = path.removeprefix("/repos/test/events")
        if method == "POST" and rest == "/git/blobs":
            raw = base64.b64decode(payload["content"])
            return 201, {
                "sha": github.git("hash-object", "-w", "--stdin", stdin=raw).strip()
            }
        if method == "POST" and rest == "/git/trees":
            index = git_dir / "api-index"
            index.unlink(missing_ok=True)
            if "base_tree" in payload:
                github.git("read-tree", payload["base_tree"], index=index)
            for entry in payload["tree"]:
                if "content" in entry:
                    entry["sha"] = github.git(
                        "hash-object",
                        "-w",
                        "--stdin",
                        stdin=entry["content"].encode(),
                    ).strip()
                if entry["sha"] is None:
                    listed = github.git(
                        "ls-files", "--", entry["path"], index=index
                    ).strip()
                    if not listed:
                        return 422, {"message": "GitRPC::BadObjectState"}
                    github.remove(entry["path"], index)
                else:
                    github.git(
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"{entry['mode']},{entry['sha']},{entry['path']}",
                        index=index,
                    )
            return 201, {"sha": github.git("write-tree", index=index).strip()}
        if method == "POST" and rest == "/git/commits":
            parents = [arg for parent in payload["parents"] for arg in ("-p", parent)]
            identity = {
                f"GIT_{role.upper()}_{key.upper()}": payload[role][key]
                for role in ("author", "committer")
                if role in payload
                for key in ("name", "email")
            }
            sha = github.git(
                "commit-tree",
                payload["tree"],
                *parents,
                "-m",
                payload["message"],
                identity=GIT_IDENTITY | identity,
            ).strip()
            return 201, {"sha": sha}
        if method == "PATCH" and rest.startswith("/git/refs/scraper/"):
            ref = rest.removeprefix("/git/")
            try:
                github.git("update-ref", ref, payload["sha"], resolve(ref))
            except subprocess.CalledProcessError:
                return 422, {"message": "Reference does not exist"}
            return 200, {"object": {"sha": payload["sha"]}}
        if method == "POST" and rest == "/git/refs":
            github.git("update-ref", payload["ref"], payload["sha"], "0" * 40)
            return 201, {"object": {"sha": payload["sha"]}}
        if method == "PATCH" and rest == "/git/refs/heads/master":
            current, new = github.head(), payload["sha"]
            if not payload.get("force"):
                try:
                    github.git("merge-base", "--is-ancestor", current, new)
                except subprocess.CalledProcessError:
                    return 422, {"message": "Update is not a fast forward"}
            github.git("update-ref", "refs/heads/master", new, current)
            return 200, {"object": {"sha": new}}
        return 404, {"message": "Not Found"}

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, body: object) -> None:
            raw = json.dumps(body).encode()
            if status == 200 and "github.raw" in self.headers.get("Accept", ""):
                raw = base64.b64decode(body["content"])  # type: ignore[index]
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self) -> None:
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            key = (self.command, path)
            github.requests.append(key)
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length)) if length else {}
            hook = github.before.pop(key, None)
            if hook is not None and (status := hook()) is not None:
                self._answer(status, {"message": "injected"})
                return
            if self.command == "GET":
                status, body = get(path, parts.query)
            else:
                status, body = write(self.command, path, payload)
            self._answer(github.lose.pop(key, status), body)

        do_GET = do_POST = do_PATCH = _handle

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    github.url = f"http://127.0.0.1:{server.server_port}"
    # serve_forever polls every 0.5s by default, so shutdown() would block up
    # to that long per test.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    monkeypatch.setattr(github_sync, "GITHUB_API_BASE", github.url)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPO", "test/events")
    try:
        yield github
    finally:
        server.shutdown()
        server.server_close()


def serve_christmas_calendar(
    local_site: LocalSite,
) -> type[HannoverChristmasCalendarSource]:
    source = HannoverChristmasCalendarSource
    fixtures = Path(__file__).parent / "fixtures" / "hannover_christmas"
    listing = fixtures.joinpath("listing.html").read_text()
    local_site.pages["/christmas"] = (200, listing)
    local_site.pages["/api/v1/view/560429/10/10/line"] = (
        200,
        fixtures.joinpath("page2.json").read_text(),
    )
    cards = listing + "".join(
        json.loads(fixtures.joinpath("page2.json").read_text())["items"]
    )
    for link in BeautifulSoup(cards, "html.parser").select("a.content__read-more"):
        path = str(link["href"])
        # httpx sends Unicode paths percent-encoded, just as a real browser does.
        local_site.pages[httpx.URL(path).raw_path.decode()] = (
            200,
            fixtures.joinpath(f"{source._identity_from_url(path)}.html").read_text(),
        )

    class LocalChristmas(source):
        CALENDAR_URL = f"{local_site.url}/christmas"

    return LocalChristmas
