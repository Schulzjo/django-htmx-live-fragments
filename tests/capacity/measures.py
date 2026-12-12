"""The connections a worker holds, as the bus and the database count them."""

from __future__ import annotations

from urllib.parse import urlsplit

import redis

from tests import postgres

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
        import psycopg

        # Asked from the server's `postgres` database: a connection to this one would count.
        admin = urlsplit(self.url)._replace(path="/postgres").geturl()
        with psycopg.connect(admin, connect_timeout=postgres.SECONDS) as connection:
            row = connection.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND backend_type = 'client backend'",
                [self.name],
            ).fetchone()
        assert row is not None
        return int(row[0])
