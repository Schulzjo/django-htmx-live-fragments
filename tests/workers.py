"""The test project served by uvicorn in a subprocess (`tests/browser/serve.py`), as a test starts it.

A subprocess, not a thread: the server is one the test process can't reach into, as in
production, so a test changes data through the server and never through the ORM here.
"""

from __future__ import annotations

import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from http import HTTPStatus
from pathlib import Path
from typing import IO
from typing import TYPE_CHECKING
from urllib.parse import urlencode
from urllib.parse import urlsplit

from tests.sse import HttpStream
from tests.sse import now_ms

if TYPE_CHECKING:
    from tests.sse import Frame
    from tests.toxiproxy import Proxy

ROOT = Path(__file__).resolve().parent.parent
STARTUP_SECONDS = 15
# Past uvicorn's graceful shutdown (serve.py), after which a worker is killed.
STOP_SECONDS = 10
REQUEST_SECONDS = 10
# A frame that is due arrives in milliseconds; a loaded CI runner can take a second.
FRAME_SECONDS = 5
# A warning in the server is an error there too, and so a 500 with a traceback on stderr.
# Django warns for every static file it streams under ASGI, which is how this project
# serves them; nothing else is let through.
WARNINGS = ("-W", "error", "-W", "ignore:StreamingHttpResponse must consume synchronous iterators:Warning")
# The address every worker binds. Toxiproxy's container reaches a worker as
# `host.docker.internal` (tests/toxiproxy.py): on the host's loopback under Docker Desktop,
# on an interface only under Linux's Docker, where CI sets `0.0.0.0`.
HOST = os.environ.get("LF_TEST_WORKER_HOST", "127.0.0.1")


class Worker:
    """One uvicorn process serving the test project; `url` is its base URL, without a trailing slash.

    With no `backend`, it serves `MemoryBackend`, as `live_url` does, and with no `database`
    (an SQLite file) or `database_url` (PostgreSQL) on `:memory:`. `proxy` is the Toxiproxy
    proxy its bus connections go through, `database_proxy` its database connections'. With
    `processes`, that many processes serve its one port, as `uvicorn --workers` does: `port`,
    or one of its own choosing. Each line of its stderr is kept in `logged` and written to
    this process's, so pytest shows what it logged with the test that failed.
    """

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        *,
        backend: str | None = None,
        backend_url: str | None = None,
        database: Path | None = None,
        database_url: str | None = None,
        proxy: Proxy | None = None,
        database_proxy: Proxy | None = None,
        processes: int = 1,
        port: int = 0,
    ) -> None:
        self.name = name
        self.proxy = proxy
        self.database_proxy = database_proxy
        self.arguments: list[str] = ["--host", HOST, "--port", str(port), "--workers", str(processes)]
        if backend is not None:
            self.arguments += ["--backend", backend]
        if backend_url is not None:
            self.arguments += ["--backend-url", backend_url]
        if database is not None:
            self.arguments += ["--database", str(database)]
        if database_url is not None:
            self.arguments += ["--database-url", database_url]
        self.process: subprocess.Popen[str] | None = None
        self.url = ""
        self.logged: list[str] = []
        self._forwarding: threading.Thread | None = None

    def start(self) -> None:
        """Starts the process, and returns once it accepts connections."""
        # Its stdin is a pipe it reads to the end: once this process is gone, however that
        # ended, the pipe closes and the server exits (serve.py).
        self.process = subprocess.Popen(  # noqa: S603
            [sys.executable, *WARNINGS, "-m", "tests.browser.serve", *self.arguments],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.process.stdout is not None
        self._forwarding = threading.Thread(target=self._forward, args=(self.process.stderr,), daemon=True)
        self._forwarding.start()
        # The server prints its port once it accepts connections. If it never does, the
        # timer ends it, and the read returns nothing.
        timer = threading.Timer(STARTUP_SECONDS, self.process.kill)
        timer.start()
        port = self.process.stdout.readline().strip()
        timer.cancel()
        if not port:
            status = self.process.wait()
            self.process = None
            message = f"worker {self.name}: uvicorn didn't start within {STARTUP_SECONDS} s (exit status {status})"
            raise RuntimeError(message)
        self.url = f"http://127.0.0.1:{port}"

    def stop(self) -> int | None:
        """Stops the process as a deployment does, with SIGTERM, and kills it if it outlasts that.

        Returns its exit status: `-SIGTERM` when the signal ended it, `0` with `processes`
        once they have stopped, `-SIGKILL` once killed; `None` if it wasn't running.
        """
        process, self.process = self.process, None
        if process is None:
            return None
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if self._forwarding is not None:
            # The pipe ends once the process has: what it logged last is kept too.
            self._forwarding.join(timeout=STOP_SECONDS)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        return process.returncode

    def _forward(self, stderr: IO[str]) -> None:
        for line in stderr:
            self.logged.append(line)
            sys.stderr.write(line)

    def post(self, path: str, data: dict[str, str]) -> tuple[int, str]:
        """A form `POST` to this worker: its status and body, whatever the status."""
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        return self._request("POST", path, urlencode(data), headers)

    def get(self, path: str) -> tuple[int, str]:
        """A `GET` from this worker, on a connection of its own: its status and body, whatever the status."""
        return self._request("GET", path, None, {})

    def _request(self, method: str, path: str, body: str | None, headers: dict[str, str]) -> tuple[int, str]:
        parts = urlsplit(self.url)
        connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=REQUEST_SECONDS)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read().decode()
        finally:
            connection.close()


def serve_options(
    settings: dict[str, object] | None = None,
    liveness_interval: float | None = None,
    last_published_ttl: float | None = None,
) -> list[str]:
    """More arguments of `serve.py`: keys added to `LIVE_FRAGMENTS`, and the worker's
    `LIVENESS_INTERVAL` and `LAST_PUBLISHED_TTL`."""
    options = []
    if settings:
        options += ["--settings", json.dumps(settings)]
    if liveness_interval is not None:
        options += ["--liveness-interval", str(liveness_interval)]
    if last_published_ttl is not None:
        options += ["--last-published-ttl", str(last_published_ttl)]
    return options


def create_note(worker: Worker) -> int:
    # Each test's database is new, so its first note would always be 1: a publish to that
    # topic by the test before would reach this one's streams as their catch-up.
    pk = uuid.uuid4().int % 2**62
    status, body = worker.post("/notes/", {"pk": str(pk), "title": "first"})
    assert (status, body) == (HTTPStatus.CREATED, str(pk))
    return pk


def rename(worker: Worker, pk: int) -> None:
    status, body = worker.post(f"/notes/{pk}/rename/", {"title": uuid.uuid4().hex})
    assert (status, body) == (HTTPStatus.OK, "renamed")


def open_stream(worker: Worker, ref: str, since: int | None = None, last_event_id: int | None = None) -> HttpStream:
    """A stream of `ref` on `worker`, once its first frame has come: once it is subscribed.

    `since` is now unless given; `last_event_id` is sent as EventSource sends it on a retry.
    """
    headers = {} if last_event_id is None else {"Last-Event-ID": str(last_event_id)}
    stream = HttpStream(f"{worker.url}/_live/stream/?f={ref}&since={now_ms() if since is None else since}", headers)
    try:
        assert stream.status == HTTPStatus.OK
        assert stream.frame(within=FRAME_SECONDS).event == "heartbeat"
    except BaseException:
        stream.close()
        raise
    return stream


def reopen(worker: Worker, ref: str, last_id: int, within: float) -> HttpStream:
    """`open_stream` resuming from `last_id`, tried again while the worker answers 503, as
    the client reopens a refused stream: a listener that is reconnecting refuses a connect."""
    deadline = time.monotonic() + within
    while True:
        headers = {"Last-Event-ID": str(last_id)}
        # A connect waits for an attempt of the listener under way, and up to CONNECT_TIMEOUT.
        stream = HttpStream(f"{worker.url}/_live/stream/?f={ref}&since={last_id}", headers, within=REQUEST_SECONDS)
        if stream.status != HTTPStatus.SERVICE_UNAVAILABLE or time.monotonic() > deadline:
            break
        stream.close()
        time.sleep(0.2)
    try:
        assert stream.status == HTTPStatus.OK
        assert stream.frame(within=FRAME_SECONDS).event == "heartbeat"
    except BaseException:
        stream.close()
        raise
    return stream


def next_event(stream: HttpStream, within: float = FRAME_SECONDS) -> Frame:
    """The next frame that isn't a heartbeat; `TimeoutError` if none comes within `within`."""
    deadline = time.monotonic() + within
    while True:
        frame = stream.frame(within=max(deadline - time.monotonic(), 0.01))
        if frame.event != "heartbeat":
            return frame
