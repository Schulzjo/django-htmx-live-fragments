"""The harness itself: two workers share one bus and one database, and a bus server restarts empty."""

from __future__ import annotations

import json
import signal
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
import redis

from tests.sse import HttpStream
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.workers import Worker

SECONDS = 5
# Long enough for a publish that went through to arrive; one that is stalled never does.
QUIET = 1.0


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


def open_stream(worker: Worker, ref: str) -> HttpStream:
    stream = HttpStream(f"{worker.url}/_live/stream/?f={ref}&since={now_ms()}")
    try:
        assert stream.status == HTTPStatus.OK
        # The first frame comes once the stream is subscribed.
        assert stream.frame(within=SECONDS).event == "heartbeat"
    except BaseException:
        stream.close()
        raise
    return stream


@pytest.mark.timeout(60)
def test_a_publish_through_one_worker_reaches_a_stream_on_the_other(workers: tuple[Worker, Worker]) -> None:
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    with open_stream(b, ref) as stream:
        rename(a, pk)

        frame = stream.frame(within=SECONDS)

    assert frame.event == "refresh"
    assert json.loads(frame.data or "") == [ref]


def subscription_connections(client: redis.Redis, library: str) -> int:
    """The bus's subscription connections opened with `library`, as each names itself."""
    return sum(entry.get("lib-name") == f"{library}-py" for entry in client.client_list(_type="pubsub"))


@pytest.mark.timeout(60)
def test_each_worker_subscribes_with_the_library_it_was_given(
    workers: tuple[Worker, Worker], bus_library: str, bus_url: str
) -> None:
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        before = subscription_connections(client, bus_library)
        # A worker's listener connects with its first stream.
        with open_stream(a, ref), open_stream(b, ref):
            assert subscription_connections(client, bus_library) - before == len(workers)
    finally:
        client.close()


@pytest.mark.timeout(60)
def test_a_stopping_worker_closes_its_open_streams(workers: tuple[Worker, Worker]) -> None:
    a, _ = workers
    pk = create_note(a)
    with open_stream(a, f"testapp.note:{pk}") as stream:
        # Ended by its SIGTERM, not killed after outlasting it.
        assert a.stop() == -signal.SIGTERM

        with pytest.raises(EOFError):
            stream.frame(within=SECONDS)


@pytest.mark.timeout(60)
def test_each_worker_reaches_the_bus_through_its_own_proxy(workers: tuple[Worker, Worker]) -> None:
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    assert a.proxy is not None
    with open_stream(a, ref) as on_a, open_stream(b, ref) as on_b:
        a.proxy.stall()
        rename(b, pk)

        frame = on_b.frame(within=SECONDS)
        assert frame.event == "refresh"
        assert json.loads(frame.data or "") == [ref]
        with pytest.raises(TimeoutError):
            on_a.frame(within=QUIET)


@pytest.mark.timeout(60)
def test_a_restarted_bus_server_has_no_data(bus_url: str, restart_bus: Callable[[], None]) -> None:
    key = f"harness:{uuid.uuid4()}"
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        assert client.set(key, "1")
        # What a server with save points does by itself, and what it loads when it starts.
        assert client.save()
        before = client.info("server")["run_id"]

        restart_bus()

        assert client.info("server")["run_id"] != before
        assert client.get(key) is None
        assert client.ping()
    finally:
        client.close()
