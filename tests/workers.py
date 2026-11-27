"""The test project served by uvicorn in a subprocess (`tests/browser/serve.py`), as a test starts it.

A subprocess, not a thread: the server is one the test process can't reach into, as in
production, so a test changes data through the server and never through the ORM here.
"""

from __future__ import annotations

import http.client
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from tests.toxiproxy import Proxy

ROOT = Path(__file__).resolve().parent.parent
STARTUP_SECONDS = 15
# Past uvicorn's graceful shutdown (serve.py), after which a worker is killed.
STOP_SECONDS = 10
REQUEST_SECONDS = 10
# A warning in the server is an error there too, and so a 500 with a traceback on stderr.
# Django warns for every static file it streams under ASGI, which is how this project
# serves them; nothing else is let through.
WARNINGS = ("-W", "error", "-W", "ignore:StreamingHttpResponse must consume synchronous iterators:Warning")


class Worker:
    """One uvicorn process serving the test project; `url` is its base URL, without a trailing slash.

    With no `backend`, it serves `MemoryBackend` on `:memory:`, as `live_url` does. Its stderr
    is the test process's, so pytest shows what it logged with the test that failed.
    """

    def __init__(
        self,
        name: str,
        backend: str | None = None,
        backend_url: str | None = None,
        database: Path | None = None,
        proxy: Proxy | None = None,
    ) -> None:
        self.name = name
        self.proxy = proxy
        self.arguments: list[str] = []
        if backend is not None:
            self.arguments += ["--backend", backend]
        if backend_url is not None:
            self.arguments += ["--backend-url", backend_url]
        if database is not None:
            self.arguments += ["--database", str(database)]
        self.process: subprocess.Popen[str] | None = None
        self.url = ""

    def start(self) -> None:
        """Starts the process, and returns once it accepts connections."""
        # Its stdin is a pipe it reads to the end: once this process is gone, however that
        # ended, the pipe closes and the server exits (serve.py).
        self.process = subprocess.Popen(  # noqa: S603
            [sys.executable, *WARNINGS, "-m", "tests.browser.serve", *self.arguments],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.process.stdout is not None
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

        Returns its exit status, `-SIGTERM` when the signal ended it; `None` if it wasn't running.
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
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()
        return process.returncode

    def post(self, path: str, data: dict[str, str]) -> tuple[int, str]:
        """A form `POST` to this worker: its status and body, whatever the status."""
        parts = urlsplit(self.url)
        connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=REQUEST_SECONDS)
        try:
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            connection.request("POST", path, body=urlencode(data), headers=headers)
            response = connection.getresponse()
            return response.status, response.read().decode()
        finally:
            connection.close()
