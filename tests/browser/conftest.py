"""Browser tests: Playwright against the test project, served by uvicorn in a subprocess (`tests/workers.py`).

A fault-injected test (docs/spec/acceptance.md#fault-injection) also takes the fixtures of
`tests/bus_fixtures.py`: `workers`, two origins; `origin`, one origin served by two
processes; and `browser_proxy`, Toxiproxy between the browser and a worker. Like a bus
test, it skips while `LF_TEST_BUS_URLS` or `LF_TEST_TOXIPROXY` is unset, and fails in CI.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from tests.browser.oracle import Oracle
from tests.bus_fixtures import _steady_bus  # noqa: F401
from tests.bus_fixtures import browser_proxy  # noqa: F401
from tests.bus_fixtures import bus_name  # noqa: F401
from tests.bus_fixtures import bus_proxies  # noqa: F401
from tests.bus_fixtures import bus_url  # noqa: F401
from tests.bus_fixtures import origin  # noqa: F401
from tests.bus_fixtures import restart_bus  # noqa: F401
from tests.bus_fixtures import toxiproxy  # noqa: F401
from tests.bus_fixtures import worker_options  # noqa: F401
from tests.bus_fixtures import workers  # noqa: F401
from tests.workers import Worker

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import BrowserContext

# The servers of CI's `browser` job: a fault-injected test runs against both
# (docs/spec/acceptance.md#fault-injection).
EXPECTED_IN_CI = {"redis8", "valkey8"}


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory is a browser test, marked or not: an unmarked one
    # would run in the server tier, where no browser is installed.
    item.add_marker(pytest.mark.browser)


@pytest.fixture(scope="session")
def live_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """The base URL of the test project under uvicorn, without a trailing slash, on an SQLite
    file: on `:memory:`, each request's database connection would find an empty database."""
    worker = Worker("live", database=tmp_path_factory.mktemp("live") / "db.sqlite3")
    try:
        worker.start()
    except RuntimeError as error:
        pytest.fail(str(error))
    try:
        # The backend is made on first use, and its last gap is when (backends.md): a page
        # rendered before then gets `refresh-all` on connect, and an extra refresh.
        assert worker.get("/harness/process/")[0] == HTTPStatus.OK
        yield worker.url
    finally:
        worker.stop()


@pytest.fixture
def bus_library(bus_name: str) -> str:  # noqa: F811 (the imported fixture, as an argument)
    """The client library of the workers' `PubSubBackend`: Valkey's on a server named
    `valkey…`, else redis-py's. Both libraries on every server is the bus tier's axis; here
    a test runs once per server."""
    return "valkey" if bus_name.startswith("valkey") else "redis"


@pytest.fixture
def oracle(context: BrowserContext) -> Oracle:
    """The freshness invariant's oracle on every page of the test's browser context: the test
    ends its scenario with `oracle.check()` (`tests/browser/oracle.py`)."""
    return Oracle(context)
