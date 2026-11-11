"""Browser tests: Playwright against the test project, served by uvicorn in a subprocess.

A subprocess, not a thread: the server is one the test process can't reach into, as in
production, so a test changes data through the server and never through the ORM here.
"""

import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
STARTUP_SECONDS = 15


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory is a browser test, marked or not: an unmarked one
    # would run in the server tier, where no browser is installed.
    item.add_marker(pytest.mark.browser)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _accepts_connections(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session")
def live_url() -> Iterator[str]:
    """The base URL of the test project under uvicorn, without a trailing slash."""
    port = _free_port()
    # The child inherits DJANGO_SETTINGS_MODULE, which pytest-django exports from --ds.
    server = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-m",
            "uvicorn",
            "tests.project.asgi:application",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
    )
    try:
        deadline = time.monotonic() + STARTUP_SECONDS
        while not _accepts_connections(port):
            if server.poll() is not None:
                pytest.fail(f"uvicorn exited with {server.returncode} before it accepted a connection")
            if time.monotonic() > deadline:
                pytest.fail(f"uvicorn accepted no connection on port {port} within {STARTUP_SECONDS} s")
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
