"""Bus tests: against real Redis and Valkey servers, named in `LF_TEST_BUS_URLS`.

`LF_TEST_BUS_URLS` is a comma-separated list of `name=url`, one per server, with `redis://`
URLs: both client libraries accept that scheme. `compose.yaml` starts the servers CI uses.
"""

import os

import pytest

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


@pytest.fixture(params=PARAMS)
def bus_url(request: pytest.FixtureRequest) -> str:
    """The URL of one bus server; the test runs once per server."""
    name: str | None = request.param
    if name is not None:
        return SERVERS[name]
    message = f"{VARIABLE} names no bus server: run `docker compose up -d` and set it as AGENTS.md shows"
    if IN_CI:
        # In CI a missing server is a broken job, and a skip would let it pass.
        pytest.fail(message)
    pytest.skip(message)
