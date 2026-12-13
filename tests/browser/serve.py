"""Serves the test project with uvicorn: `python -m tests.browser.serve`, started by `tests/workers.py`.

With no arguments it serves `MemoryBackend` on `:memory:`. `--backend`, `--backend-url` and
`--settings` (more keys, as JSON) set `LIVE_FRAGMENTS`, `--liveness-interval` and
`--last-published-ttl` the module constants `LIVENESS_INTERVAL` and `LAST_PUBLISHED_TTL`,
and `--database` an SQLite file, or `--database-url` a PostgreSQL database, migrated before
serving, that several servers can share.
`--workers` serves one socket from that many processes, as `uvicorn --workers` does, and
`--host` is the address bound. The server binds `--port`, or a port of its own choosing,
and prints it once it accepts connections (with `--workers`, once every process does), so
no other process can take the port between choosing and binding. It exits when its stdin closes,
which is when the pytest process that started it is gone, however that ended, and each of
its worker processes exits when it is gone.
"""

import argparse
import json
import os
import socket
import sys
import threading
import time

import django
import uvicorn
from django.core.management import call_command
from uvicorn.supervisors import Multiprocess

from django_live_fragments import conf

# A stopping worker closes its open streams after this long (docs/spec/stream.md#stream-lifecycle).
GRACEFUL_SHUTDOWN_SECONDS = 5
# Past tests/workers.py's STARTUP_SECONDS, which ends a server that hasn't printed its port.
READY_SECONDS = 60
# How the process that parses the arguments tells the processes that serve.
LIVENESS_VARIABLE = "LF_TEST_LIVENESS_INTERVAL"
TTL_VARIABLE = "LF_TEST_LAST_PUBLISHED_TTL"
DATABASE_URL_VARIABLE = "LF_TEST_DATABASE_URL"
DATABASE_POOL_VARIABLE = "LF_TEST_DATABASE_POOL"
SERVER_VARIABLE = "LF_TEST_SERVER_PID"
ORPHAN_POLL_SECONDS = 0.5


class Server(uvicorn.Server):
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started and sockets:
            print(sockets[0].getsockname()[1], flush=True)  # noqa: T201


class Supervisor(Multiprocess):
    """uvicorn's `--workers`, which prints the port once every process has started serving."""

    def init_processes(self) -> None:
        super().init_processes()
        # Each check gets the full wait: they run one after the other, once all are spawned.
        if all(process.wait_until_ready(READY_SECONDS, self.should_exit) for process in self.processes):
            print(self.sockets[0].getsockname()[1], flush=True)  # noqa: T201


def application() -> object:
    """The test project, as each process that serves loads it (uvicorn's `factory`).

    A worker process of `--workers` is spawned, a new interpreter: what `main()` sets in its
    own modules doesn't reach it, so the overrides come through the environment.
    """
    interval = os.environ.get(LIVENESS_VARIABLE)
    if interval is not None:
        conf.LIVENESS_INTERVAL = float(interval)
    ttl = os.environ.get(TTL_VARIABLE)
    if ttl is not None:
        conf.LAST_PUBLISHED_TTL = float(ttl)
    server = int(os.environ[SERVER_VARIABLE])
    if server != os.getpid():
        threading.Thread(target=_exit_when_orphaned, args=(server,), daemon=True).start()
    from tests.project.asgi import application as project

    return project


def _exit_when_stdin_closes() -> None:
    sys.stdin.read()
    os._exit(0)


def _exit_when_orphaned(server: int) -> None:
    # A spawned process's stdin is /dev/null, so it watches its parent instead: by the
    # server's pid, since a parent gone before this process loaded the app left it another.
    while os.getppid() == server:
        time.sleep(ORPHAN_POLL_SECONDS)
    os._exit(0)


def _configure(arguments: argparse.Namespace) -> None:
    """The environment `tests/project/settings.py` and `application()` read, set before Django loads."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.project.settings")
    os.environ[SERVER_VARIABLE] = str(os.getpid())
    live_fragments = {
        key: value
        for key, value in (("BACKEND", arguments.backend), ("BACKEND_URL", arguments.backend_url))
        if value is not None
    }
    if arguments.settings is not None:
        live_fragments.update(json.loads(arguments.settings))
    if live_fragments:
        os.environ["LF_TEST_LIVE_FRAGMENTS"] = json.dumps(live_fragments)
    if arguments.database is not None:
        os.environ["LF_TEST_DATABASE"] = arguments.database
    if arguments.database_url is not None:
        os.environ[DATABASE_URL_VARIABLE] = arguments.database_url
    if arguments.database_pool is not None:
        os.environ[DATABASE_POOL_VARIABLE] = str(arguments.database_pool)
    if arguments.liveness_interval is not None:
        os.environ[LIVENESS_VARIABLE] = str(arguments.liveness_interval)
    if arguments.last_published_ttl is not None:
        os.environ[TTL_VARIABLE] = str(arguments.last_published_ttl)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", help="LIVE_FRAGMENTS['BACKEND']")
    parser.add_argument("--backend-url", help="LIVE_FRAGMENTS['BACKEND_URL']")
    parser.add_argument("--settings", help="more LIVE_FRAGMENTS keys, as a JSON object")
    parser.add_argument("--liveness-interval", type=float, help="the module constant LIVENESS_INTERVAL, in seconds")
    parser.add_argument("--last-published-ttl", type=float, help="the module constant LAST_PUBLISHED_TTL, in seconds")
    parser.add_argument("--database", help="an SQLite file for the default database, migrated before serving")
    parser.add_argument("--database-url", help="a PostgreSQL database for the default one, migrated before serving")
    parser.add_argument(
        "--database-pool", type=int, help="with --database-url, Django's connection pool, at most this many"
    )
    parser.add_argument("--workers", type=int, default=1, help="processes serving the one socket")
    parser.add_argument("--host", default="127.0.0.1", help="the address bound")
    parser.add_argument("--port", type=int, default=0, help="the port bound; 0 for one of its own choosing")
    arguments = parser.parse_args()
    threading.Thread(target=_exit_when_stdin_closes, daemon=True).start()
    _configure(arguments)
    if arguments.database is not None or arguments.database_url is not None:
        django.setup()
        # The test apps have no migrations: their tables are made from their models, as
        # pytest-django does, once the tables of the migrated apps they point to exist. A
        # single `migrate` makes them first, which PostgreSQL refuses and SQLite doesn't check.
        call_command("migrate", verbosity=0)
        call_command("migrate", run_syncdb=True, verbosity=0)
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((arguments.host, arguments.port))
    config = uvicorn.Config(
        "tests.browser.serve:application",
        factory=True,
        workers=arguments.workers,
        log_level="warning",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    with listener:
        if arguments.workers > 1:
            Supervisor(config, sockets=[listener]).run()
        else:
            Server(config).run(sockets=[listener])


if __name__ == "__main__":
    main()
