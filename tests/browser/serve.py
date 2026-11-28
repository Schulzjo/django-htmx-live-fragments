"""Serves the test project with uvicorn: `python -m tests.browser.serve`, started by `tests/workers.py`.

With no arguments it serves `MemoryBackend` on `:memory:`. `--backend`, `--backend-url` and
`--settings` (more keys, as JSON) set `LIVE_FRAGMENTS`, `--liveness-interval` the module
constant `LIVENESS_INTERVAL`, and `--database` an SQLite file, migrated before serving, that
several servers can share. The server binds a port of its own choosing and prints it once
it accepts connections, so no other process can take the port between choosing and
binding. It exits when its stdin closes, which is when the pytest process that started it
is gone, however that ended.
"""

import argparse
import json
import os
import socket
import sys
import threading

import django
import uvicorn
from django.core.management import call_command

from django_live_fragments import conf

# A stopping worker closes its open streams after this long (docs/spec/stream.md#stream-lifecycle).
GRACEFUL_SHUTDOWN_SECONDS = 5


class Server(uvicorn.Server):
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started and sockets:
            print(sockets[0].getsockname()[1], flush=True)  # noqa: T201


def _exit_when_stdin_closes() -> None:
    sys.stdin.read()
    os._exit(0)


def _configure(arguments: argparse.Namespace) -> None:
    """The environment `tests/project/settings.py` reads, set before Django loads it."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.project.settings")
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", help="LIVE_FRAGMENTS['BACKEND']")
    parser.add_argument("--backend-url", help="LIVE_FRAGMENTS['BACKEND_URL']")
    parser.add_argument("--settings", help="more LIVE_FRAGMENTS keys, as a JSON object")
    parser.add_argument("--liveness-interval", type=float, help="the module constant LIVENESS_INTERVAL, in seconds")
    parser.add_argument("--database", help="an SQLite file for the default database, migrated before serving")
    arguments = parser.parse_args()
    threading.Thread(target=_exit_when_stdin_closes, daemon=True).start()
    _configure(arguments)
    if arguments.liveness_interval is not None:
        conf.LIVENESS_INTERVAL = arguments.liveness_interval
    if arguments.database is not None:
        django.setup()
        # The test app has no migrations: its tables are made from its models, as pytest-django does.
        call_command("migrate", run_syncdb=True, verbosity=0)
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    config = uvicorn.Config(
        "tests.project.asgi:application", log_level="warning", timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS
    )
    Server(config).run(sockets=[listener])


if __name__ == "__main__":
    main()
