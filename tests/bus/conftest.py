"""Bus tests: against real Redis and Valkey servers, with the fixtures of `tests/bus_fixtures.py`."""

import pytest

from tests.bus_fixtures import _steady_bus  # noqa: F401
from tests.bus_fixtures import bus_library  # noqa: F401
from tests.bus_fixtures import bus_name  # noqa: F401
from tests.bus_fixtures import bus_proxies  # noqa: F401
from tests.bus_fixtures import bus_proxy  # noqa: F401
from tests.bus_fixtures import bus_url  # noqa: F401
from tests.bus_fixtures import restart_bus  # noqa: F401
from tests.bus_fixtures import toxiproxy  # noqa: F401
from tests.bus_fixtures import worker_database  # noqa: F401
from tests.bus_fixtures import worker_options  # noqa: F401
from tests.bus_fixtures import workers  # noqa: F401

# The servers of compose.yaml and of CI's `bus` job.
EXPECTED_IN_CI = {"redis7", "redis8", "valkey8"}


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory needs a bus, marked or not: an unmarked one would
    # run in the server tier, where there is none.
    item.add_marker(pytest.mark.bus)
