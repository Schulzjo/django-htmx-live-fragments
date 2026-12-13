"""Capacity tests: many streams against one worker, measured (docs/spec/acceptance.md#capacity-and-endurance).

`uv run pytest -m capacity` runs them, by hand or in CI's `capacity` workflow. Each serves the
test project from one uvicorn process on `PubSubBackend` and PostgreSQL, opens streams with
the load driver (`tests/capacity/driver.py`), and reads the worker's cost from outside its
process (`tests/capacity/process.py`), the bus's connections from `CLIENT LIST` and the
database's from `pg_stat_activity`. Every measure is recorded with the machine's description
(`tests/capacity/results.py`); a row with a target asserts it after recording all of them.
Like a bus test, a capacity test skips while `LF_TEST_BUS_URLS` or `LF_TEST_POSTGRES` is
unset, and fails in CI.
"""

from __future__ import annotations

import contextlib
import resource
import subprocess
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
import redis

from tests.bus_fixtures import RESTART_SECONDS
from tests.bus_fixtures import _container_publishing
from tests.bus_fixtures import _steady_bus  # noqa: F401
from tests.bus_fixtures import bus_name  # noqa: F401
from tests.bus_fixtures import bus_proxies  # noqa: F401
from tests.bus_fixtures import postgres_database  # noqa: F401
from tests.bus_fixtures import postgres_server  # noqa: F401
from tests.bus_fixtures import toxiproxy  # noqa: F401
from tests.capacity import measures
from tests.capacity import results as recorded
from tests.pubsub_backends import FORCED
from tests.workers import Worker
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from tests.toxiproxy import Proxy

# The bus database the worker selects: `CLIENT LIST` tells its connections from any other
# client's by it.
BUS_DATABASE = 7
# Sockets for the streams in this process and in the worker, which inherits the limit, and
# for everything else either opens.
FILE_DESCRIPTORS = 8192
# `pooled_worker`: one process per core of the reference runner, each with a pool; the
# pools together stay under PostgreSQL's default 100 connections.
POOLED_PROCESSES = 4
POOL_SIZE = 20
# `rotating_worker`'s settings: a stream rotates every 16 to 24 s, its ids kept recent.
ROTATING: dict[str, object] = {"HEARTBEAT_SECONDS": 5, "STREAM_MAX_AGE": 20}
RESULTS = pytest.StashKey["recorded.Results"]()


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory is a capacity test, marked or not: an unmarked one
    # would run in the server tier, with no bus and no database.
    item.add_marker(pytest.mark.capacity)


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    results = config.stash.get(RESULTS, None)
    if results is not None and results.rows:
        terminalreporter.section("capacity")
        for line in recorded.save(results).splitlines():
            terminalreporter.write_line(line)


@pytest.fixture
def results(request: pytest.FixtureRequest) -> recorded.Results:
    """The run's measures, written at its end (`tests/capacity/results.py`)."""
    if RESULTS not in request.config.stash:
        request.config.stash[RESULTS] = recorded.Results()
    return request.config.stash[RESULTS]


@pytest.fixture
def bus_url(bus_name: str) -> str:  # noqa: F811 (the imported fixture, as an argument)
    """The URL of the bus server, on `BUS_DATABASE`."""
    from tests.bus_fixtures import SERVERS

    return urlsplit(SERVERS[bus_name])._replace(path=f"/{BUS_DATABASE}").geturl()


@pytest.fixture
def bus_clients(bus_url: str) -> Iterator[measures.BusClients]:
    """The worker's connections to the bus, as `CLIENT LIST` shows them."""
    clients = measures.BusClients(bus_url)
    try:
        yield clients
    finally:
        clients.close()


@pytest.fixture
def database_connections(postgres_database: str) -> measures.DatabaseConnections:  # noqa: F811
    """The connections to the test's database, as `pg_stat_activity` shows them."""
    return measures.DatabaseConnections(postgres_database)


@contextlib.contextmanager
def _workers(  # noqa: PLR0913
    names: list[str],
    bus_url: str,
    server: str,
    database_url: str,
    *,
    pool: int | None = None,
    processes: int = 1,
    options: list[str] | None = None,
) -> Iterator[list[Worker]]:
    """Uvicorn servers of the test project on `PubSubBackend` and one PostgreSQL database,
    each of `processes` processes, through Django's connection pool of at most `pool` per
    process if given, with more `serve.py` `options`, started one after the other (the
    first migrates it), stopped after the test."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = FILE_DESCRIPTORS if hard == resource.RLIM_INFINITY else min(FILE_DESCRIPTORS, hard)
    if soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    library = "valkey" if server.startswith("valkey") else "redis"
    with contextlib.ExitStack() as cleanup:
        started = []
        for name in names:
            worker = Worker(
                name, backend=FORCED[library], backend_url=bus_url, database_url=database_url, processes=processes
            )
            if pool is not None:
                worker.arguments += ["--database-pool", str(pool)]
            worker.arguments += options or []
            cleanup.callback(worker.stop)
            worker.start()
            started.append(worker)
        yield started


@pytest.fixture
def capacity_worker(bus_url: str, bus_name: str, postgres_database: str) -> Iterator[Worker]:  # noqa: F811
    """One uvicorn process serving the test project on `PubSubBackend` and the test's
    PostgreSQL database, stopped after the test."""
    with _workers(["capacity"], bus_url, bus_name, postgres_database) as workers:
        yield workers[0]


@pytest.fixture
def pooled_worker(bus_url: str, bus_name: str, postgres_database: str) -> Iterator[Worker]:  # noqa: F811
    """`POOLED_PROCESSES` processes serving one port, as `uvicorn --workers` does, each with
    Django's connection pool of at most `POOL_SIZE`: a request then waits for a connection
    instead of opening one past the server's limit."""
    with _workers(
        ["pooled"], bus_url, bus_name, postgres_database, pool=POOL_SIZE, processes=POOLED_PROCESSES
    ) as workers:
        yield workers[0]


@pytest.fixture
def capacity_workers(bus_url: str, bus_name: str, postgres_database: str) -> Iterator[tuple[Worker, Worker]]:  # noqa: F811
    """Two such processes, `a` and `b`, on one bus and one database: two processes of one
    deployment."""
    with _workers(["a", "b"], bus_url, bus_name, postgres_database) as (a, b):
        yield a, b


@pytest.fixture
def proxied_pooled_worker(
    bus_proxies: Callable[[], Proxy],  # noqa: F811
    bus_url: str,
    bus_name: str,  # noqa: F811
    postgres_database: str,  # noqa: F811
) -> Iterator[Worker]:
    """`pooled_worker` in the fault-injection setup (docs/spec/acceptance.md#fault-injection):
    its bus connections go through a Toxiproxy proxy, healed before it stops."""
    proxy = bus_proxies()
    with contextlib.ExitStack() as cleanup:
        workers = cleanup.enter_context(
            _workers(
                ["proxied"],
                proxy.url_for(bus_url),
                bus_name,
                postgres_database,
                pool=POOL_SIZE,
                processes=POOLED_PROCESSES,
            )
        )
        cleanup.callback(proxy.heal)
        yield workers[0]


@pytest.fixture
def rotating_worker(bus_url: str, bus_name: str, postgres_database: str) -> Iterator[Worker]:  # noqa: F811
    """`pooled_worker` with `ROTATING`'s settings."""
    with _workers(
        ["rotating"],
        bus_url,
        bus_name,
        postgres_database,
        pool=POOL_SIZE,
        processes=POOLED_PROCESSES,
        options=serve_options(ROTATING),
    ) as workers:
        yield workers[0]


class BusStop:
    """Stops and starts the container of the bus server at `url`, as an outage does."""

    def __init__(self, url: str) -> None:
        self.url = url
        port = urlsplit(url).port
        assert port is not None
        self.container = _container_publishing(port)
        self.stopped = False

    def stop(self) -> None:
        self._docker("stop", "--time", "5", self.container)
        self.stopped = True

    def start(self) -> float:
        """Starts the server again: when it answered, by `time.monotonic()`."""
        self._docker("start", self.container)
        self.stopped = False
        client = redis.Redis.from_url(self.url, socket_timeout=measures.SECONDS)
        deadline = time.monotonic() + RESTART_SECONDS
        try:
            while True:
                try:
                    client.ping()
                    return time.monotonic()
                except (redis.ConnectionError, redis.TimeoutError, redis.BusyLoadingError):
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
        finally:
            client.close()

    def _docker(self, *arguments: str) -> None:
        subprocess.run(["docker", *arguments], capture_output=True, check=True, timeout=RESTART_SECONDS)  # noqa: S603, S607


@pytest.fixture
def bus_stop(bus_url: str) -> Iterator[BusStop]:
    """Stops and starts the bus server's container; started again after the test if it
    was left stopped."""
    stop = BusStop(bus_url)
    try:
        yield stop
    finally:
        if stop.stopped:
            stop.start()
