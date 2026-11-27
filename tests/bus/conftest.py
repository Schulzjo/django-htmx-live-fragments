"""Bus tests: against real Redis and Valkey servers, named in `LF_TEST_BUS_URLS`.

`LF_TEST_BUS_URLS` is a comma-separated list of `name=url`, one per server, with `redis://`
URLs: both client libraries accept that scheme. `compose.yaml` starts the servers CI uses.
`LF_TEST_TOXIPROXY` is the URL of Toxiproxy's HTTP API, which reaches each server by its
name, on port 6379, as compose and CI name their services (`tests/toxiproxy.py`).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from tests import toxiproxy as toxiproxy_api

if TYPE_CHECKING:
    from collections.abc import Iterator

VARIABLE = "LF_TEST_BUS_URLS"
# The servers of compose.yaml and of CI's `bus` job.
EXPECTED_IN_CI = {"redis7", "redis8", "valkey8"}


def _servers() -> dict[str, str]:
    servers: dict[str, str] = {}
    for item in filter(None, (item.strip() for item in os.environ.get(VARIABLE, "").split(","))):
        name, equals, url = item.partition("=")
        problem = (
            f"expected name=url, got {item!r}"
            if not (name and equals and url)
            else f"{name!r} is named twice"
            if name in servers
            else None
        )
        if problem:
            message = f"{VARIABLE}: {problem}"
            raise pytest.UsageError(message)
        servers[name] = url
    return servers


SERVERS = _servers()
IN_CI = os.environ.get("CI", "").lower() not in {"", "0", "false"}
PARAMS: list[object] = [*sorted(SERVERS)] or [pytest.param(None, id="no-server")]


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory needs a bus, marked or not: an unmarked one would
    # run in the server tier, where there is none.
    item.add_marker(pytest.mark.bus)


def _missing(message: str) -> None:
    if IN_CI:
        # In CI a missing server is a broken job, and a skip would let it pass.
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture(params=PARAMS)
def bus_name(request: pytest.FixtureRequest) -> str:
    """The name of one bus server in `LF_TEST_BUS_URLS`; the test runs once per server."""
    name: str | None = request.param
    if name is None:
        _missing(f"{VARIABLE} names no bus server: run `docker compose up -d` and set it as AGENTS.md shows")
    assert name is not None
    return name


@pytest.fixture
def bus_url(bus_name: str) -> str:
    """The URL of one bus server; the test runs once per server."""
    return SERVERS[bus_name]


@pytest.fixture(scope="session")
def toxiproxy() -> toxiproxy_api.Toxiproxy:
    """Toxiproxy's API, cleared of the proxies a killed run left behind."""
    url = os.environ.get(toxiproxy_api.VARIABLE, "")
    if not url:
        _missing(f"{toxiproxy_api.VARIABLE} is unset: run `docker compose up -d` and set it as AGENTS.md shows")
    api = toxiproxy_api.Toxiproxy(url)
    api.remove_leftovers()
    return api


@pytest.fixture
def bus_proxy(toxiproxy: toxiproxy_api.Toxiproxy, bus_name: str) -> Iterator[toxiproxy_api.Proxy]:
    """A proxy in front of the bus server the test runs against, removed after the test."""
    proxy = toxiproxy.create(upstream=f"{bus_name}:6379")
    try:
        yield proxy
    finally:
        toxiproxy.delete(proxy)
