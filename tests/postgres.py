"""PostgreSQL for the fault rows that cut a worker off from its database
(docs/spec/acceptance.md#fault-injection): every other test serves SQLite.

`LF_TEST_POSTGRES` is the URL of a server, as `compose.yaml` and CI's browser job serve it,
whose user may create databases. Each test gets a new database on it, dropped after the
test, and its workers reach that database through Toxiproxy, which reaches the server as
`UPSTREAM`. `psycopg` comes with the `browser` dependency group only, so it is imported
where it is used.
"""

from __future__ import annotations

import uuid
from typing import LiteralString
from urllib.parse import urlsplit

VARIABLE = "LF_TEST_POSTGRES"
# The server as Toxiproxy's container reaches it: by compose's and CI's service name.
UPSTREAM = "postgres:5432"
# The databases the tests make, and drop at the start of a run if a killed one left any.
PREFIX = "lf_test_"
SECONDS = 5


def create_database(url: str) -> str:
    """A new, empty database on the server at `url`: the URL of it."""
    name = f"{PREFIX}{uuid.uuid4().hex}"
    _run(url, "CREATE DATABASE {}", name)
    return _named(url, name)


def drop_database(url: str) -> None:
    """Drops the database at `url`, closing whatever is still connected to it."""
    _run(url, "DROP DATABASE IF EXISTS {} WITH (FORCE)", urlsplit(url).path.lstrip("/"))


def drop_leftovers(url: str) -> None:
    """Drops every database a test made on the server at `url`."""
    import psycopg

    with psycopg.connect(url, connect_timeout=SECONDS) as connection:
        found = connection.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", [f"{PREFIX}%"]).fetchall()
    for (name,) in found:
        drop_database(_named(url, name))


def _named(url: str, name: str) -> str:
    return urlsplit(url)._replace(path=f"/{name}").geturl()


def _run(url: str, statement: LiteralString, name: str) -> None:
    """Runs `statement` with `name` quoted as its one identifier."""
    import psycopg
    from psycopg import sql

    # CREATE and DROP DATABASE refuse to run inside a transaction, and a database can't be
    # dropped from a connection to it: this connects to the server's `postgres` database.
    with psycopg.connect(_named(url, "postgres"), connect_timeout=SECONDS, autocommit=True) as connection:
        connection.execute(sql.SQL(statement).format(sql.Identifier(name)))
