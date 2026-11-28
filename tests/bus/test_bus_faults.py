"""Bus faults against the test project served by two workers, each through its own proxy.

The required tests `dead subscription`, `bus gap` and `fresh bus`, and the fault row "Kill the
bus server mid-stream, restart it" (docs/spec/acceptance.md#fault-injection) for what the
server alone shows; the same rows run under the oracle once the client can verify.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
import redis

from tests.pubsub_backends import FORCED
from tests.sse import now_ms
from tests.workers import ROOT
from tests.workers import create_note
from tests.workers import next_event
from tests.workers import open_stream
from tests.workers import rename
from tests.workers import reopen

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from tests.workers import Worker

SECONDS = 5
# A worker's listener is back at most RECONNECT_BACKOFF's cap plus PUBLISH_TIMEOUT, plus
# one connect, after the bus is (docs/spec/backends.md#the-two-backends).
BACK_SECONDS = 20
VIEW = "stream.md#the-stream-view"
LIFECYCLE = "stream.md#stream-lifecycle"


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself."""
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


def publish_elsewhere(topic: str, library: str, bus_url: str) -> None:
    """`refresh(topic)` in a process of its own, as a cron job or a task worker publishes."""
    given = {"BACKEND": FORCED[library], "BACKEND_URL": bus_url}
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "django", "refresh_topic", topic],
        cwd=ROOT,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.project.settings",
            "LF_TEST_LIVE_FRAGMENTS": json.dumps(given),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (done.returncode, done.stderr) == (0, "")


def refs(data: str | None) -> list[str]:
    loaded: list[str] = json.loads(data or "")
    return loaded


# ---- dead subscription ----


@pytest.mark.spec(VIEW)
@pytest.mark.required("dead subscription")
@pytest.mark.timeout(60)
def test_a_stopped_listener_ends_its_streams_and_the_next_connect_starts_one(workers: tuple[Worker, Worker]) -> None:
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    with open_stream(a, ref) as stream:
        assert a.post("/listener/stop/", {}) == (HTTPStatus.OK, "stopped")

        # A stream whose listener stopped would otherwise look healthy and deliver nothing.
        with pytest.raises(EOFError):
            next_event(stream)

    with open_stream(a, ref) as again:
        rename(b, pk)

        frame = next_event(again)

    assert (frame.event, refs(frame.data)) == ("refresh", [ref])


@pytest.mark.spec(VIEW)
@pytest.mark.required("dead subscription")
@pytest.mark.timeout(60)
def test_a_dropped_listener_connection_sends_refresh_all_to_its_open_streams(workers: tuple[Worker, Worker]) -> None:
    a, b = workers
    assert a.proxy is not None
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    with open_stream(a, ref) as first, open_stream(a, ref) as second, open_stream(b, ref) as elsewhere:
        # Every connection through A's proxy is closed: its listener's, and its publisher's.
        a.proxy.down()
        a.proxy.up()

        assert next_event(first, within=BACK_SECONDS).event == "refresh-all"
        assert next_event(second, within=SECONDS).event == "refresh-all"
        rename(b, pk)
        for stream in (first, second):
            frame = next_event(stream)
            assert (frame.event, refs(frame.data)) == ("refresh", [ref])
        # B's listener kept its connection: the publish is its next frame, no refresh-all before it.
        frame = next_event(elsewhere)
        assert (frame.event, refs(frame.data)) == ("refresh", [ref])


# ---- bus gap ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("bus gap")
@pytest.mark.timeout(90)
def test_a_stream_that_ended_in_an_outage_gets_refresh_all_on_the_other_worker(workers: tuple[Worker, Worker]) -> None:
    a, b = workers
    assert a.proxy is not None
    assert b.proxy is not None
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    since = now_ms()
    # B has a stream through the outage, so that its own listener is the one that reconnects.
    with open_stream(b, ref) as on_b:
        stream = open_stream(a, ref, since=since)
        a.proxy.down()
        b.proxy.down()
        stream.close()
        # The publish fails, so the bus records no time for it; the request still succeeds.
        rename(a, pk)
        a.proxy.up()
        b.proxy.up()

        assert next_event(on_b, within=BACK_SECONDS).event == "refresh-all"
        with reopen(b, ref, since, within=BACK_SECONDS) as again:
            frame = next_event(again)

    assert frame.event == "refresh-all"


# ---- fresh bus ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("fresh bus")
@pytest.mark.timeout(120)
def test_a_bus_restarted_empty_while_no_worker_ran_sends_refresh_all(
    workers: tuple[Worker, Worker], bus_library: str, bus_url: str, restart_bus: Callable[[], None]
) -> None:
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    since = now_ms()
    open_stream(a, ref, since=since).close()
    a.stop()
    b.stop()

    publish_elsewhere(f"note:{pk}", bus_library, bus_url)
    restart_bus()
    a.start()
    b.start()

    with reopen(a, ref, since, within=BACK_SECONDS) as again:
        frame = next_event(again)

    # No listener was connected to see the bus lose the publish's time.
    assert frame.event == "refresh-all"


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("fresh bus")
@pytest.mark.timeout(90)
def test_workers_restarted_with_the_bus_intact_catch_up_without_refresh_all(
    direct: redis.Redis,
    workers: tuple[Worker, Worker],
    bus_library: str,
    bus_url: str,
) -> None:
    # A bus with its data, and no gap from an earlier test inside this one's margin.
    direct.set("lf:alive", 1)
    direct.delete("lf:gap")
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    since = now_ms()
    open_stream(a, ref, since=since).close()
    a.stop()
    b.stop()

    publish_elsewhere(f"note:{pk}", bus_library, bus_url)
    a.start()
    b.start()

    with reopen(a, ref, since, within=BACK_SECONDS) as again:
        frame = next_event(again)

    # Caught up from the time the bus kept: the publish, and nothing more.
    assert (frame.event, refs(frame.data)) == ("refresh", [ref])


# ---- the bus server killed and restarted ----


@pytest.mark.spec("backends.md#the-two-backends")
@pytest.mark.timeout(120)
def test_a_bus_killed_and_restarted_sends_refresh_all_to_every_stream(
    workers: tuple[Worker, Worker], restart_bus: Callable[[], None]
) -> None:
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    with open_stream(a, ref) as on_a, open_stream(b, ref) as on_b:
        restart_bus()

        assert next_event(on_a, within=BACK_SECONDS).event == "refresh-all"
        assert next_event(on_b, within=BACK_SECONDS).event == "refresh-all"
        rename(b, pk)
        for stream in (on_a, on_b):
            frame = next_event(stream)
            assert (frame.event, refs(frame.data)) == ("refresh", [ref])
