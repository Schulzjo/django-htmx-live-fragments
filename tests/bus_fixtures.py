"""The fixtures of the tests that need a real Redis or Valkey server, named in `LF_TEST_BUS_URLS`.

The bus tier (`tests/bus/`) and the browser tier's fault-injected tests (`tests/browser/`)
import them into their conftests. `LF_TEST_BUS_URLS` is a comma-separated list of
`name=url`, one per server, with `redis://` URLs: both client libraries accept that scheme.
`compose.yaml` starts the servers CI uses. `LF_TEST_TOXIPROXY` is the URL of Toxiproxy's
HTTP API, which reaches each server by its name, on port 6379, as compose and CI name their
services (`tests/toxiproxy.py`). `workers` serves the test project from two uvicorn
processes (`tests/workers.py`), each its own origin, `origin` from two processes behind one,
`browser_proxy` puts a proxy in front of a worker, and `restart_bus` restarts a server with
`docker`, which the tier that uses it needs on the `PATH`. `postgres_database` is a new
database on the PostgreSQL server `LF_TEST_POSTGRES` names (`tests/postgres.py`), which a
test module gives `workers` by overriding `worker_database` with `postgres_databases`.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import time
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

import pytest
import redis

from tests import postgres
from tests import toxiproxy as toxiproxy_api
from tests.pubsub_backends import FORCED
from tests.workers import Worker

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from pathlib import Path

VARIABLE = "LF_TEST_BUS_URLS"
# `Worker`'s arguments that say which database it serves.
Served = dict[str, Any]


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


@pytest.fixture(params=["redis", "valkey"])
def bus_library(request: pytest.FixtureRequest) -> str:
    """The client library the workers' `PubSubBackend` uses; the test runs once per library."""
    library: str = request.param
    return library


@pytest.fixture
def bus_proxies(toxiproxy: toxiproxy_api.Toxiproxy, bus_name: str) -> Iterator[Callable[[], toxiproxy_api.Proxy]]:
    """Makes proxies in front of the bus server the test runs against, removed after the test."""
    # Each proxy is deleted, also after deleting another raised.
    with contextlib.ExitStack() as cleanup:

        def make() -> toxiproxy_api.Proxy:
            proxy = toxiproxy.create(upstream=f"{bus_name}:6379")
            cleanup.callback(toxiproxy.delete, proxy)
            return proxy

        yield make


@pytest.fixture
def worker_options() -> list[str]:
    """More arguments of each worker `workers` starts (`tests.workers.serve_options`); a test
    module that needs some overrides this fixture."""
    return []


@pytest.fixture(scope="session")
def postgres_server() -> str:
    """The URL of the PostgreSQL server, cleared of the databases a killed run left behind."""
    url = os.environ.get(postgres.VARIABLE, "")
    if not url:
        _missing(f"{postgres.VARIABLE} is unset: run `docker compose up -d` and set it as AGENTS.md shows")
    postgres.drop_leftovers(url)
    return url


@pytest.fixture
def postgres_database(postgres_server: str) -> Iterator[str]:
    """The URL of a new, empty database on the PostgreSQL server, dropped after the test."""
    url = postgres.create_database(postgres_server)
    try:
        yield url
    finally:
        postgres.drop_database(url)


@pytest.fixture
def postgres_databases(postgres_database: str, toxiproxy: toxiproxy_api.Toxiproxy) -> Iterator[Callable[[], Served]]:
    """`worker_database` on PostgreSQL: each worker reaches the test's database through a proxy
    of its own (`Worker.database_proxy`), so that one worker can be cut off from it alone. The
    proxies are removed after the test."""
    with contextlib.ExitStack() as cleanup:

        def make() -> Served:
            proxy = toxiproxy.create(upstream=postgres.UPSTREAM)
            cleanup.callback(toxiproxy.delete, proxy)
            return {"database_url": proxy.url_for(postgres_database), "database_proxy": proxy}

        yield make


@pytest.fixture
def worker_database(tmp_path: Path) -> Callable[[], Served]:
    """The database of each worker `workers` starts, as `Worker`'s arguments: one SQLite file
    for both. A test module that cuts a worker off from its database overrides this fixture
    with `postgres_databases`."""
    database = tmp_path / "db.sqlite3"
    return lambda: {"database": database}


@pytest.fixture
def workers(
    bus_proxies: Callable[[], toxiproxy_api.Proxy],
    bus_url: str,
    bus_library: str,
    worker_options: list[str],
    worker_database: Callable[[], Served],
) -> Iterator[tuple[Worker, Worker]]:
    """Two workers serving the test project from one database (`worker_database`), each with
    `PubSubBackend` through a proxy of its own to the bus server the test runs against, so
    that one worker's bus connection can be faulted alone. They are stopped after the test,
    and their proxies removed after that."""
    started: list[Worker] = []
    # Every step of the cleanup runs, also after one raises: last in, first out, so each
    # proxy is healed before its worker stops.
    with contextlib.ExitStack() as cleanup:
        for name in ("a", "b"):
            proxy = bus_proxies()
            worker = Worker(
                name, backend=FORCED[bus_library], backend_url=proxy.url_for(bus_url), proxy=proxy, **worker_database()
            )
            worker.arguments += worker_options
            cleanup.callback(worker.stop)
            cleanup.callback(proxy.heal)
            if worker.database_proxy is not None:
                cleanup.callback(worker.database_proxy.heal)
            # One after the other: the first migrates the file, and the second finds it done.
            worker.start()
            started.append(worker)
        yield started[0], started[1]


@pytest.fixture
def origin(
    bus_proxies: Callable[[], toxiproxy_api.Proxy],
    bus_url: str,
    bus_library: str,
    worker_options: list[str],
    tmp_path: Path,
) -> Iterator[Worker]:
    """One origin that two uvicorn processes serve, as `uvicorn --workers 2` does, each with
    `PubSubBackend` through one proxy to the bus server: a page's stream and each of its
    refreshes reach either process. Stopped after the test, and its proxy removed."""
    proxy = bus_proxies()
    worker = Worker(
        "origin",
        backend=FORCED[bus_library],
        backend_url=proxy.url_for(bus_url),
        database=tmp_path / "db.sqlite3",
        proxy=proxy,
        processes=2,
    )
    worker.arguments += worker_options
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(worker.stop)
        cleanup.callback(proxy.heal)
        worker.start()
        yield worker


@pytest.fixture
def browser_proxy(toxiproxy: toxiproxy_api.Toxiproxy) -> Iterator[Callable[[str], toxiproxy_api.Proxy]]:
    """Makes a proxy between the browser and the worker whose base URL is given, removed after
    the test. The browser opens `proxy.url_for(url)`, and the proxy's faults act on the
    connections made to it, and on no other."""
    with contextlib.ExitStack() as cleanup:

        def make(url: str) -> toxiproxy_api.Proxy:
            proxy = toxiproxy.create(upstream=f"{toxiproxy_api.HOST}:{urlsplit(url).port}")
            cleanup.callback(toxiproxy.delete, proxy)
            return proxy

        yield make


RESTART_SECONDS = 30
# `docker restart` alone: a loaded CI runner took 30 s to report a container that had exited
# in 0.2 s, and killing the client there fails a restart the daemon goes on to finish. What
# the tests bound is how soon the bus answers again, after it returns (RESTART_SECONDS).
DOCKER_RESTART_SECONDS = 120


def _container_publishing(port: int) -> str:
    found = subprocess.run(  # noqa: S603
        ["docker", "ps", "--quiet", "--filter", f"publish={port}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        timeout=RESTART_SECONDS,
    ).stdout.split()
    if len(found) != 1:
        message = f"expected one container publishing port {port}, found {found or 'none'}"
        raise RuntimeError(message)
    return found[0]


@pytest.fixture
def restart_bus(bus_url: str) -> Callable[[], None]:
    """Restarts the bus server the test runs against, which comes back without its data, as
    a server without persistence does; returns once it answers.

    CI's servers keep the image's default save points, so a plain restart would save the
    data on SIGTERM and load it again: the data is flushed and saved first."""
    port = urlsplit(bus_url).port
    assert port is not None

    def restart() -> None:
        container = _container_publishing(port)
        client = redis.Redis.from_url(bus_url, socket_timeout=toxiproxy_api.SECONDS)
        try:
            client.config_set("save", "")
            client.flushall()
            client.save()
            subprocess.run(  # noqa: S603
                ["docker", "restart", container],  # noqa: S607
                capture_output=True,
                check=True,
                timeout=DOCKER_RESTART_SECONDS,
            )
            deadline = time.monotonic() + RESTART_SECONDS
            while True:
                try:
                    # A listener connected through the restart may already have written these.
                    keys = set(client.keys()) - {b"lf:alive", b"lf:gap"}
                    break
                except (redis.ConnectionError, redis.TimeoutError, redis.BusyLoadingError):
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)
        finally:
            client.close()
        assert not keys, f"the bus server on port {port} restarted with {len(keys)} keys"

    return restart


@pytest.fixture(autouse=True)
def _steady_bus(request: pytest.FixtureRequest) -> None:
    """A test on a bus starts with `lf:alive` set and no `lf:gap`, as a bus is once its first
    listener has connected, long after any outage. A gap the test before recorded, or a
    marker that an emptied server lacks, would make the catch-up of every stream that
    connects in the next CATCH_UP_MARGIN a `refresh-all` (docs/spec/stream.md#stream-lifecycle)."""
    if "bus_url" not in request.fixturenames:
        return
    client = redis.Redis.from_url(request.getfixturevalue("bus_url"), socket_timeout=toxiproxy_api.SECONDS)
    try:
        client.set("lf:alive", 1)
        client.delete("lf:gap")
    finally:
        client.close()
