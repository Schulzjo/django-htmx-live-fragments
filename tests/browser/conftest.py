"""Browser tests: Playwright against the test project, served by uvicorn in a subprocess.

A subprocess, not a thread: the server is one the test process can't reach into, as in
production, so a test changes data through the server and never through the ORM here.
"""

import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
STARTUP_SECONDS = 15
# A warning in the server is an error there too, and so a 500 with a traceback on stderr.
# Django warns for every static file it streams under ASGI, which is how this project
# serves them; nothing else is let through.
WARNINGS = ("-W", "error", "-W", "ignore:StreamingHttpResponse must consume synchronous iterators:Warning")


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory is a browser test, marked or not: an unmarked one
    # would run in the server tier, where no browser is installed.
    item.add_marker(pytest.mark.browser)


@pytest.fixture(scope="session")
def live_url() -> Iterator[str]:
    """The base URL of the test project under uvicorn, without a trailing slash."""
    server = subprocess.Popen(  # noqa: S603
        [sys.executable, *WARNINGS, "-m", "tests.browser.serve"],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert server.stdin is not None
    assert server.stdout is not None
    try:
        # The server prints its port once it accepts connections. If it never does, the
        # timer ends it, and the read returns nothing.
        timer = threading.Timer(STARTUP_SECONDS, server.kill)
        timer.start()
        port = server.stdout.readline().strip()
        timer.cancel()
        if not port:
            pytest.fail(f"uvicorn didn't start within {STARTUP_SECONDS} s (exit status {server.wait()})")
        yield f"http://127.0.0.1:{port}"
    finally:
        # Closing its stdin is what tells the server to exit (tests/browser/serve.py).
        server.stdin.close()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        server.stdout.close()
