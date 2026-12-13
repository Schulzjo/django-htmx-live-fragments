"""The connections a worker holds, as the bus and the database count them."""

from __future__ import annotations

import json
import statistics
import threading
import time
from collections import Counter
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Self
from urllib.parse import urlencode
from urllib.parse import urlsplit

import redis

from tests import postgres

if TYPE_CHECKING:
    from types import TracebackType

    from tests.workers import Worker

SECONDS = 5
# Requests to a worker of several processes, until each process has answered one: each
# request reaches any one of them.
ASKS = 200
# A replaced process serves within this: its graceful shutdown, then a new interpreter.
REPLACED_SECONDS = 60
# Refs per request to the oracle's `versions` view, well within a URL's length.
VERSIONS_AT_ONCE = 50


class BusClients:
    """The bus's clients on the database of `url`, as `CLIENT LIST` shows them, but this one."""

    def __init__(self, url: str) -> None:
        self.client = redis.Redis.from_url(url, socket_timeout=SECONDS)
        self.database = self.client.connection_pool.connection_kwargs.get("db", 0)
        self.own = self.client.client_id()

    def _others(self) -> list[dict[str, str]]:
        return [
            client
            for client in self.client.client_list()
            if int(client["db"]) == self.database and int(client["id"]) != self.own
        ]

    def subscription_connections(self) -> int:
        """The clients subscribed to a channel or a pattern."""
        return sum(1 for client in self._others() if _subscribed(client))

    def command_connections(self) -> int:
        """Every other client."""
        return sum(1 for client in self._others() if not _subscribed(client))

    def close(self) -> None:
        self.client.close()


def _subscribed(client: dict[str, str]) -> bool:
    # `ssub`, a shard channel's count, is missing before Redis 7.
    return any(int(client.get(field, 0)) > 0 for field in ("sub", "psub", "ssub"))


class DatabaseConnections:
    """The connections to the PostgreSQL database at `url`, as `pg_stat_activity` shows them."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.name = urlsplit(url).path.lstrip("/")

    def count(self) -> int:
        return int(
            self._one(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND backend_type = 'client backend'",
                [self.name],
            )
        )

    def _one(self, query: str, parameters: list[str]) -> int:
        import psycopg

        # Asked from the server's `postgres` database: a connection to this one would count.
        admin = urlsplit(self.url)._replace(path="/postgres").geturl()
        with psycopg.connect(admin, connect_timeout=postgres.SECONDS) as connection:
            row = connection.execute(query, parameters).fetchone()
        assert row is not None
        return int(row[0])

    def peak(self, every: float = 0.1) -> Peak:
        """The most connections at once while the returned context is open, read every `every` s."""
        return Peak(self, every)


class Peak:
    """The highest of `DatabaseConnections.count()` read by a thread while open, in `value`."""

    def __init__(self, connections: DatabaseConnections, every: float) -> None:
        self.connections = connections
        self.every = every
        self.value = 0
        self.readings = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.value = max(self.value, self.connections.count())
            self.readings += 1
            self._stop.wait(self.every)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self._stop.set()
        self._thread.join(timeout=SECONDS)


def pool_stats(worker: Worker, processes: int) -> dict[str, int]:
    """The counters of the worker's connection pools, each process's since it started: the
    sum of each counter, and the size of one pool."""
    by_pid: dict[int, dict[str, int]] = {}
    for _ in range(ASKS):
        status, body = worker.get("/harness/pool/")
        assert status == HTTPStatus.OK, body
        stats = json.loads(body)
        by_pid[stats.pop("pid")] = stats
        if len(by_pid) == processes:
            break
    assert len(by_pid) == processes, f"heard from {len(by_pid)} of {processes} processes"
    summed: dict[str, int] = {}
    for stats in by_pid.values():
        for name, value in stats.items():
            summed[name] = summed.get(name, 0) + value
    summed["max_size"] = next(iter(by_pid.values()))["max_size"]
    return summed


def worker_pids(worker: Worker, processes: int) -> Counter[int]:
    """The pids of the worker's processes, each with how many requests it answered until
    every one had answered."""
    answered: Counter[int] = Counter()
    for _ in range(ASKS):
        status, body = worker.get("/harness/process/")
        assert status == HTTPStatus.OK, body
        answered[json.loads(body)["pid"]] += 1
        if len(answered) == processes:
            return answered
    message = f"heard from {len(answered)} of {processes} processes"
    raise AssertionError(message)


def replaced(worker: Worker, stopped: int, processes: int) -> float:
    """When, by `time.monotonic()`, `processes` processes other than `stopped` all answered."""
    deadline = time.monotonic() + REPLACED_SECONDS
    while True:
        try:
            answered = worker_pids(worker, processes)
        except AssertionError:
            answered = Counter()
        if len(answered) == processes and stopped not in answered:
            return time.monotonic()
        assert time.monotonic() < deadline, f"process {stopped} wasn't replaced within {REPLACED_SECONDS} s"
        time.sleep(0.2)


def versions(worker: Worker, refs: list[str]) -> dict[str, str | None]:
    """Each ref's version as the database gives it now, by the oracle's `versions` view
    (docs/spec/acceptance.md#the-freshness-invariant); none for a ref that is gone."""
    found: dict[str, str | None] = {}
    for start in range(0, len(refs), VERSIONS_AT_ONCE):
        batch = refs[start : start + VERSIONS_AT_ONCE]
        status, body = worker.get(f"/oracle/versions/?{urlencode([('f', ref) for ref in batch])}")
        assert status == HTTPStatus.OK, body
        answered = json.loads(body)
        found.update({ref: answered["versions"].get(ref) for ref in batch})
    return found


def growth(values: list[float]) -> float:
    """How much `values` grew, as a share: the median of their last tenth over the median of
    their first tenth, less one. A median, so that a spike in either tenth moves neither."""
    tenth = max(1, len(values) // 10)
    first = statistics.median(values[:tenth])
    return statistics.median(values[-tenth:]) / first - 1
