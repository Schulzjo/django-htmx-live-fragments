"""The harness of the fault-injected browser tests: workers on a bus, one origin with two
processes, and Toxiproxy between the browser and a worker (docs/spec/acceptance.md#fault-injection)."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
import redis
from playwright.sync_api import Page
from playwright.sync_api import Response
from playwright.sync_api import expect

from tests.browser.conftest import EXPECTED_IN_CI
from tests.bus_fixtures import IN_CI
from tests.bus_fixtures import SERVERS
from tests.bus_fixtures import subscription_connections
from tests.pubsub_backends import FORCED
from tests.sse import HttpStream
from tests.sse import now_ms
from tests.workers import FRAME_SECONDS
from tests.workers import ROOT
from tests.workers import WARNINGS
from tests.workers import Worker
from tests.workers import create_note
from tests.workers import next_event
from tests.workers import open_stream
from tests.workers import rename
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from pathlib import Path

    from tests.toxiproxy import Proxy

HEARTBEAT = 1.0
# Requests, each on a new connection, until both processes of one origin have answered one.
ATTEMPTS = 200
# Streams opened until both processes of one origin hold one.
STREAMS = 30
# The library tests/browser/conftest.py's `bus_library` gives each of CI's servers.
LIBRARY_OF = {"redis7": "redis", "redis8": "redis", "valkey8": "valkey"}
# Long enough for a publish that went through to arrive; one that is stalled never does.
QUIET = 1.0
LIVENESS_INTERVAL = 7.5
# A process polls its parent twice a second; loading the test project takes a second or two.
ORPHAN_SECONDS = 15


@pytest.mark.skipif(not IN_CI, reason="a contributor may run against any server; CI runs against both")
def test_ci_names_redis_8_and_valkey_8() -> None:
    assert set(SERVERS) == EXPECTED_IN_CI


def test_a_page_served_through_a_proxy_loads(page: Page, live_url: str, browser_proxy: Callable[[str], Proxy]) -> None:
    proxy = browser_proxy(live_url)
    responses: dict[str, Response] = {}
    page.on("response", lambda response: responses.update({urlsplit(response.url).path: response}))

    document = page.goto(f"{proxy.url_for(live_url)}/harness/")

    expect(page.locator("html")).to_have_attribute("data-probe", "ran")
    script = responses["/static/testapp/probe.js"]
    assert document is not None
    assert [(urlsplit(response.url).port, response.status) for response in (document, script)] == [
        (proxy.port, HTTPStatus.OK),
        (proxy.port, HTTPStatus.OK),
    ]


@pytest.fixture
def heartbeating(tmp_path: Path) -> Iterator[Worker]:
    """A worker on `MemoryBackend` whose streams send a heartbeat every `HEARTBEAT` seconds."""
    worker = Worker("heartbeating", database=tmp_path / "db.sqlite3")
    worker.arguments += serve_options(settings={"HEARTBEAT_SECONDS": HEARTBEAT})
    worker.start()
    try:
        yield worker
    finally:
        worker.stop()


@pytest.mark.timeout(60)
def test_a_stalled_proxy_holds_a_stream_open_and_delivers_nothing(
    heartbeating: Worker, browser_proxy: Callable[[str], Proxy]
) -> None:
    proxy = browser_proxy(heartbeating.url)
    ref = f"testapp.note:{create_note(heartbeating)}"
    with HttpStream(f"{proxy.url_for(heartbeating.url)}/_live/stream/?f={ref}&since={now_ms()}") as stream:
        assert stream.status == HTTPStatus.OK
        # The first heartbeat comes at once, the next after `HEARTBEAT`: the stream is live
        # through the proxy. A catch-up may come in between.
        assert stream.frame(within=FRAME_SECONDS).event == "heartbeat"
        while stream.frame(within=FRAME_SECONDS).event != "heartbeat":
            pass

        proxy.stall()

        # TimeoutError: the connection is open and silent. A closed one raises EOFError.
        with pytest.raises(TimeoutError):
            stream.frame(within=3 * HEARTBEAT)


def answers(worker: Worker, processes: int) -> dict[int, dict[str, object]]:
    """What `harness/process/` answers, per process, once `processes` processes have answered:
    requests on a new connection each, since the kernel picks the process that accepts one."""
    answered: dict[int, dict[str, object]] = {}
    for _ in range(ATTEMPTS):
        status, body = worker.get("/harness/process/")
        assert status == HTTPStatus.OK
        answer = json.loads(body)
        answered[answer["pid"]] = answer
        if len(answered) == processes:
            return answered
    pytest.fail(f"{len(answered)} of {processes} processes answered {ATTEMPTS} requests")


def test_both_processes_of_one_origin_serve_with_the_server_s_own_library(origin: Worker, bus_name: str) -> None:
    if bus_name not in LIBRARY_OF:
        pytest.skip(f"{bus_name!r} is not one of CI's servers, which pair with a library each")

    backends = {answer["backend"] for answer in answers(origin, 2).values()}

    assert backends == {FORCED[LIBRARY_OF[bus_name]]}


@pytest.mark.timeout(60)
def test_a_publish_through_one_origin_reaches_its_streams_on_both_processes_through_its_proxy(
    origin: Worker, bus_url: str, bus_library: str
) -> None:
    pk = create_note(origin)
    ref = f"testapp.note:{pk}"
    client = redis.Redis.from_url(bus_url, socket_timeout=FRAME_SECONDS)
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(client.close)
        before = subscription_connections(client, bus_library)
        streams: list[HttpStream] = []
        # Each process's listener subscribes with its first stream, on whichever process
        # accepted it: streams are opened until both have.
        while subscription_connections(client, bus_library) - before < 2:  # noqa: PLR2004
            assert len(streams) < STREAMS, f"{STREAMS} streams, all on one process"
            streams.append(cleanup.enter_context(open_stream(origin, ref)))

        rename(origin, pk)

        for stream in streams:
            frame = next_event(stream)
            assert (frame.event, json.loads(frame.data or "")) == ("refresh", [ref])

        # Both processes reach the bus through the proxy, and no other way.
        assert origin.proxy is not None
        origin.proxy.stall()
        rename(origin, pk)

        with pytest.raises(TimeoutError):
            next_event(streams[0], within=QUIET)


@contextlib.contextmanager
def serving(worker: Worker) -> Iterator[Worker]:
    worker.start()
    try:
        yield worker
    finally:
        worker.stop()


@pytest.mark.parametrize("processes", [1, 2])
def test_every_process_that_serves_applies_the_liveness_interval(processes: int, tmp_path: Path) -> None:
    worker = Worker("liveness", database=tmp_path / "db.sqlite3", processes=processes)
    worker.arguments += serve_options(liveness_interval=LIVENESS_INTERVAL)

    with serving(worker):
        intervals = [answer["liveness_interval"] for answer in answers(worker, processes).values()]

    assert intervals == [LIVENESS_INTERVAL] * processes


def alive(pids: set[int]) -> set[int]:
    """Those of `pids` still running, `ORPHAN_SECONDS` from now at the latest."""
    deadline = time.monotonic() + ORPHAN_SECONDS
    while True:
        running = set()
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            running.add(pid)
        if not running or time.monotonic() > deadline:
            return running
        time.sleep(0.1)


def end(pids: set[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.timeout(60)
def test_the_processes_of_a_worker_end_when_it_is_killed(tmp_path: Path) -> None:
    worker = Worker("orphans", database=tmp_path / "db.sqlite3", processes=2)
    with serving(worker):
        pids = set(answers(worker, 2))
        assert worker.process is not None

        worker.process.kill()

        try:
            assert alive(pids) == set()
        finally:
            end(pids)


@pytest.mark.timeout(60)
def test_the_processes_of_a_worker_killed_while_they_start_end_too() -> None:
    # Started by hand: `Worker.start` returns only once its processes serve.
    server = subprocess.Popen(  # noqa: S603
        [sys.executable, *WARNINGS, "-m", "tests.browser.serve", "--workers", "2"],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    pids: set[int] = set()
    try:
        deadline = time.monotonic() + ORPHAN_SECONDS
        while len(pids) < 2 and time.monotonic() < deadline:  # noqa: PLR2004
            found = subprocess.run(  # noqa: S603
                ["pgrep", "-P", str(server.pid), "-f", "multiprocessing-fork"],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
            )
            pids = {int(pid) for pid in found.stdout.split()}
        assert len(pids) == 2, f"the server spawned {sorted(pids)}"  # noqa: PLR2004

        # Before either has loaded the test project, which takes them a second or more.
        server.kill()

        assert alive(pids) == set()
    finally:
        server.kill()
        server.wait()
        assert server.stdin is not None
        server.stdin.close()
        end(pids)


def test_a_page_loads_from_each_of_two_workers(page: Page, workers: tuple[Worker, Worker]) -> None:
    for worker in workers:
        page.goto(f"{worker.url}/harness/?{uuid.uuid4().hex}")

        expect(page.locator("html")).to_have_attribute("data-probe", "ran")
