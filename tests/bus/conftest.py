"""Bus tests: against real Redis and Valkey servers, named in `LF_TEST_BUS_URLS`.

`LF_TEST_BUS_URLS` is a comma-separated list of `name=url`, one per server, with `redis://`
URLs: both client libraries accept that scheme. `compose.yaml` starts the servers CI uses.
"""

import os

import pytest

VARIABLE = "LF_TEST_BUS_URLS"
SERVERS = dict(item.split("=", 1) for item in os.environ.get(VARIABLE, "").split(",") if item)


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory needs a bus, marked or not: an unmarked one would
    # run in the server tier, where there is none.
    item.add_marker(pytest.mark.bus)


PARAMS: list[str | None] = [*sorted(SERVERS)] or [None]


@pytest.fixture(params=PARAMS)
def bus_url(request: pytest.FixtureRequest) -> str:
    """The URL of one bus server; the test runs once per server."""
    name: str | None = request.param
    if name is not None:
        return SERVERS[name]
    message = f"{VARIABLE} names no bus server: run `docker compose up -d` and set it as AGENTS.md shows"
    if os.environ.get("CI"):
        # In CI a missing server is a broken job, and a skip would let it pass.
        pytest.fail(message)
    pytest.skip(message)
