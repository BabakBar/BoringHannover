"""The shared client: who it says it is, how fast it asks, when it asks again."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import httpx
import pytest

from boringhannover.sources import base
from boringhannover.sources.base import create_http_client


if TYPE_CHECKING:
    from conftest import LocalSite


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every sleep, on a clock that only sleeping moves."""
    slept: list[float] = []
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0 + sum(slept))
    monkeypatch.setattr(time, "sleep", slept.append)
    monkeypatch.setattr(base, "_last_request", {})
    return slept


def test_client_names_the_project_and_a_contact(local_site: LocalSite) -> None:
    local_site.pages["/"] = (200, "ok")
    with create_http_client() as client:
        client.get(local_site.url)

    (agent,) = local_site.user_agents
    assert agent.startswith("BoringHannover (+https://boringhannover.de/impressum/;")


def test_requests_to_one_host_are_spaced_across_clients(
    local_site: LocalSite, clock: list[float]
) -> None:
    local_site.pages["/"] = (200, "ok")
    for _ in range(2):
        with create_http_client() as client:
            client.get(local_site.url)
            # The same server under another name is another host.
            client.get(local_site.url.replace("127.0.0.1", "localhost"))

    assert clock == [1.0]


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_transient_failure_is_retried(
    status: int, local_site: LocalSite, clock: list[float]
) -> None:
    local_site.pages["/"] = (200, "ok")
    local_site.once["/"] = [(status, "")]
    with create_http_client() as client:
        assert client.get(local_site.url).text == "ok"

    assert len(local_site.requests) == 2
    assert clock == [2.0]


@pytest.mark.parametrize("status", [403, 404, 500])
def test_a_definite_answer_is_not_retried(
    status: int, local_site: LocalSite, clock: list[float]
) -> None:
    local_site.pages["/"] = (status, "")
    with create_http_client() as client:
        assert client.get(local_site.url).status_code == status

    assert len(local_site.requests) == 1
    assert clock == []


def test_retries_are_bounded_and_a_dead_host_costs_them_once(
    local_site: LocalSite, clock: list[float]
) -> None:
    local_site.pages["/"] = (503, "")
    with create_http_client() as client:
        assert client.get(local_site.url).status_code == 503
        assert len(local_site.requests) == 3
        client.get(local_site.url)

    assert len(local_site.requests) == 4


def test_connection_failure_is_retried_then_raised(clock: list[float]) -> None:
    with create_http_client() as client, pytest.raises(httpx.ConnectError):
        client.get("http://127.0.0.1:1/")

    assert clock == [2.0, 4.0]


@pytest.mark.parametrize(
    ("retry_after", "waited"), [("7", 7.0), ("86400", 30.0), ("soon", 2.0)]
)
def test_retry_after_is_honoured_up_to_a_limit(
    retry_after: str,
    waited: float,
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [
        httpx.Response(429, headers={"Retry-After": retry_after}),
        httpx.Response(200),
    ]
    monkeypatch.setattr(httpx.Client, "send", lambda *_a, **_k: answers.pop(0))
    with create_http_client() as client:
        assert client.get("https://example.com/").status_code == 200

    assert clock == [waited]
