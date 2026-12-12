"""The connections a worker holds, as the bus and the database count them."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING
from typing import Self
from urllib.parse import urlsplit

import redis

from tests import postgres

if TYPE_CHECKING:
    from types import TracebackType

SECONDS = 5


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
