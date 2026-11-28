"""A publisher whose clock is behind the workers', and whose send is held, against two workers.

The required test `slow publish`, and the fault row "Publisher's clock 1.5 s behind the web
worker's" (docs/spec/acceptance.md#fault-injection). The publisher is this process, through a
proxy of its own; the workers ping the bus twice a second and send a heartbeat four times a
second, so that a stream's last id is close to the moment it dropped.
"""

from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import redis
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import conf
from django_live_fragments.backends import pubsub
from tests.pubsub_backends import FORCED
from tests.sse import now_ms
from tests.workers import FRAME_SECONDS
from tests.workers import create_note
from tests.workers import next_event
from tests.workers import open_stream
from tests.workers import reopen
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.toxiproxy import Proxy
    from tests.workers import Worker

SECONDS = 5
CLOCK_BEHIND = 1.5
HELD_MS = 1900
# The stream drops this long into the held send, before the publish reaches the bus.
DROP_AT = 1.5
TIME = "wire-format.md#time"


@pytest.fixture
def worker_options() -> list[str]:
    return serve_options(settings={"HEARTBEAT_SECONDS": 0.25}, liveness_interval=0.5)


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def publisher(monkeypatch: pytest.MonkeyPatch, bus_library: str, bus_proxy: Proxy, bus_url: str) -> PubSubBackend:
    """`PubSubBackend` in this process, its clock CLOCK_BEHIND seconds behind the workers'."""
    # Room for the held send on a loaded runner: the margin under test is the workers'.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 5.0)
    given = {"BACKEND": FORCED[bus_library], "BACKEND_URL": bus_proxy.url_for(bus_url)}
    with override_settings(LIVE_FRAGMENTS=given):
        backend: PubSubBackend = import_string(FORCED[bus_library])()
    behind = SimpleNamespace(time=lambda: time.time() - CLOCK_BEHIND, monotonic=time.monotonic)
    monkeypatch.setattr(pubsub, "time", behind)
    return backend


def stamp_of(direct: redis.Redis, topic: str) -> int:
    """The time the publisher stamped its last publish to `topic` with, as the bus keeps it."""
    hashed = hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]
    return int(direct.get(f"lf:last:{hashed}") or 0)


def refs(data: str | None) -> list[str]:
    loaded: list[str] = json.loads(data or "")
    return loaded


@pytest.mark.spec(TIME)
@pytest.mark.required("slow publish")
@pytest.mark.timeout(60)
def test_a_slow_publish_stamped_before_the_last_id_is_caught_up(
    workers: tuple[Worker, Worker], publisher: PubSubBackend, bus_proxy: Proxy, direct: redis.Redis
) -> None:
    a, b = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    topic = f"note:{pk}"
    # Its connection open before its sends are held, as a publisher's usually is.
    publisher.publish("warm-up")
    stream = open_stream(a, ref)
    with ThreadPoolExecutor(1) as pool:
        try:
            bus_proxy.latency(HELD_MS, stream="upstream")
            started = time.monotonic()
            sending = pool.submit(publisher.publish, topic)
            frames = []
            while time.monotonic() - started < DROP_AT:
                frames.append(stream.frame(within=FRAME_SECONDS))
        finally:
            stream.close()
        sending.result(timeout=2 * SECONDS)

    # The stream dropped before the publish reached the bus, with an id later than its stamp.
    assert [frame.event for frame in frames] == ["heartbeat"] * len(frames)
    last = int(frames[-1].id or 0)
    assert last > stamp_of(direct, topic)
    with reopen(b, ref, last, within=SECONDS) as again:
        frame = next_event(again)
    assert (frame.event, refs(frame.data)) == ("refresh", [ref])


@pytest.mark.spec(TIME)
@pytest.mark.timeout(60)
def test_a_publish_from_a_clock_behind_between_render_and_connect_is_caught_up(
    workers: tuple[Worker, Worker], publisher: PubSubBackend, direct: redis.Redis
) -> None:
    a, _ = workers
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    rendered = now_ms()

    publisher.publish(f"note:{pk}")

    assert stamp_of(direct, f"note:{pk}") < rendered
    with open_stream(a, ref, since=rendered) as stream:
        frame = next_event(stream)
    assert (frame.event, refs(frame.data)) == ("refresh", [ref])
