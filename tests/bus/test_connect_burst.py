"""Connects that arrive together share a `SUBSCRIBE`, against real servers, with each client library.

One `SUBSCRIBE` is in flight at a time, and the next carries the topics of every connect that
waited for it (docs/spec/backends.md#the-two-backends). A lost connection is closed apart from
the next attempt (docs/spec/backends.md#pubsubbackend-and-its-client-libraries).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from typing import TYPE_CHECKING
from typing import Any

import pytest
import redis
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import conf
from tests.pubsub_backends import FORCED

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.backends.pubsub import PubSubBackend
    from django_live_fragments.backends.pubsub import _Listener
    from tests.toxiproxy import Proxy

SECONDS = 5
BURST = 50
INTERFACE = "backends.md#interface"
BACKENDS = "backends.md#the-two-backends"
LIBRARIES = "backends.md#pubsubbackend-and-its-client-libraries"


@pytest.fixture(params=["redis", "valkey"])
def library(request: pytest.FixtureRequest) -> str:
    name: str = request.param
    return name


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def build(library: str) -> Callable[[str], PubSubBackend]:
    def built(url: str) -> PubSubBackend:
        with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": url}):
            backend: PubSubBackend = import_string(FORCED[library])()
        return backend

    return built


def a_topic() -> str:
    return f"burst:{uuid.uuid4().hex}"


def channel(topic: str) -> str:
    return f"lf:{hashlib.sha256(topic.encode('utf-8')).hexdigest()[:32]}"


def numsub(direct: redis.Redis, topic: str) -> int:
    counts: list[tuple[bytes, int]] = direct.pubsub_numsub(channel(topic))  # type: ignore[assignment]
    return int(counts[0][1])


def listener_of(backend: PubSubBackend) -> _Listener:
    return backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001


async def eventually(condition: Callable[[], bool], within: float = SECONDS) -> bool:
    deadline = time.monotonic() + within
    # The bus and the listener change without an event this test could wait for.
    while not condition() and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    return condition()


async def next_item(subscription: Subscription) -> str | object:
    return await asyncio.wait_for(subscription.queue.get(), SECONDS)


async def connect(backend: PubSubBackend, topic: str) -> Subscription:
    """What the stream view does on the bus for a new stream, under its `CONNECT_TIMEOUT`."""
    async with asyncio.timeout(conf.CONNECT_TIMEOUT):
        subscription = await backend.subscribe([topic])
        await backend.last_published([topic])
        await backend.last_gap()
    return subscription


async def three_sharing(backend: PubSubBackend, bus_proxy: Proxy) -> tuple[list[str], list[asyncio.Future[Any]]]:
    """A subscribe in flight with every command held 400 ms, then two that wait for it together.

    Returns once the two share a `SUBSCRIBE` the bus hasn't confirmed yet.
    """
    await backend.subscribe([a_topic()])
    bus_proxy.latency(400, stream="upstream")
    topics = [a_topic() for _ in range(3)]
    first = asyncio.ensure_future(backend.subscribe([topics[0]]))
    listener = listener_of(backend)
    assert await eventually(lambda: channel(topics[0]) in listener.waiting)
    rest = [asyncio.ensure_future(backend.subscribe([topic])) for topic in topics[1:]]
    # Both in one SUBSCRIBE, sent once the first was confirmed: unconfirmed together.
    assert await eventually(lambda: all(channel(topic) in listener.waiting for topic in topics[1:]))
    return topics, [first, *rest]


# ---- the required test ----


@pytest.mark.spec(BACKENDS)
@pytest.mark.required("connect burst")
@pytest.mark.asyncio
async def test_fifty_subscribes_at_once_with_the_bus_200_ms_away_all_succeed(
    build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    bus_proxy.latency(200)
    topics = [a_topic() for _ in range(BURST)]

    results = await asyncio.gather(*(connect(backend, topic) for topic in topics), return_exceptions=True)

    failed = [result for result in results if isinstance(result, BaseException)]
    assert failed == [], f"{len(failed)} of {BURST} connects failed: {failed[:3]}"
    subscription: Subscription = results[-1]  # type: ignore[assignment]
    bus_proxy.heal()
    backend.publish(topics[-1])
    assert await next_item(subscription) == topics[-1]


# ---- sharing a SUBSCRIBE, and leaving it ----


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_connect_cancelled_while_it_sends_a_shared_subscribe_counts_no_topic(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    topics, (first, sender, rider) = await three_sharing(backend, bus_proxy)

    sender.cancel()

    with pytest.raises(asyncio.CancelledError):
        await sender
    await first
    subscription = await asyncio.wait_for(rider, SECONDS)
    direct.publish(channel(topics[2]), "1")
    assert await next_item(subscription) == topics[2]
    assert await eventually(lambda: numsub(direct, topics[1]) == 0)


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_connect_cancelled_while_its_topic_rides_anothers_subscribe_is_unsubscribed_afterwards(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    topics, (first, sender, rider) = await three_sharing(backend, bus_proxy)

    rider.cancel()

    with pytest.raises(asyncio.CancelledError):
        await rider
    await first
    subscription = await asyncio.wait_for(sender, SECONDS)
    direct.publish(channel(topics[1]), "1")
    assert await next_item(subscription) == topics[1]
    # Sent on the rider's behalf, and confirmed after it left: no subscription counts it.
    assert await eventually(lambda: numsub(direct, topics[2]) == 0)
    assert channel(topics[2]) not in listener_of(backend).subscribed


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_connect_cancelled_before_its_topic_is_sent_leaves_it_out_of_the_next_subscribe(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    bus_proxy.latency(400, stream="upstream")
    first_topic, left, stays = a_topic(), a_topic(), a_topic()
    first = asyncio.ensure_future(backend.subscribe([first_topic]))
    listener = listener_of(backend)
    assert await eventually(lambda: channel(first_topic) in listener.waiting)
    leaving = asyncio.ensure_future(backend.subscribe([left]))
    staying = asyncio.ensure_future(backend.subscribe([stays]))
    await asyncio.sleep(0.05)

    leaving.cancel()

    with pytest.raises(asyncio.CancelledError):
        await leaving
    assert await eventually(lambda: channel(stays) in listener.waiting)
    assert channel(left) not in listener.waiting
    await first
    await asyncio.wait_for(staying, SECONDS)
    await asyncio.sleep(0.5)
    assert numsub(direct, left) == 0


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_topic_subscribed_again_right_after_its_unsubscribe_delivers(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    topic = a_topic()
    await (await backend.subscribe([topic])).close()
    bus_proxy.latency(200, stream="upstream")

    again, _ = await asyncio.wait_for(
        asyncio.gather(backend.subscribe([topic]), backend.subscribe([a_topic()])), SECONDS
    )

    direct.publish(channel(topic), "1")
    assert await next_item(again) == topic
    assert numsub(direct, topic) == 1


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_lost_connection_wakes_every_subscribe_that_waits(
    build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str, library: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    bus_proxy.latency(400, stream="upstream")
    first_topic = a_topic()
    waiting = [asyncio.ensure_future(backend.subscribe([first_topic]))]
    assert await eventually(lambda: channel(first_topic) in listener_of(backend).waiting)
    waiting += [asyncio.ensure_future(backend.subscribe([a_topic()])) for _ in range(10)]
    await asyncio.sleep(0.05)

    bus_proxy.down()

    results = await asyncio.wait_for(asyncio.gather(*waiting, return_exceptions=True), SECONDS)
    errors = import_string(f"{library}.exceptions.ConnectionError")
    assert all(isinstance(result, errors) for result in results), results


# ---- the close of a lost connection ----


def hang_first_close(backend: PubSubBackend, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The next `PubSub.aclose()` never returns until cancelled; what happened to it is recorded."""
    pubsub_class = backend._library.asyncio.client.PubSub  # noqa: SLF001
    original = pubsub_class.aclose
    seen: list[str] = []

    async def aclose(self: Any) -> None:
        if seen:
            await original(self)
            return
        seen.append("called")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append("cancelled")
            raise

    monkeypatch.setattr(pubsub_class, "aclose", aclose)
    return seen


@pytest.mark.spec(LIBRARIES)
@pytest.mark.asyncio
async def test_a_close_that_never_returns_doesnt_hold_the_next_attempt(
    monkeypatch: pytest.MonkeyPatch, direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 10.0)
    backend = build(bus_url)
    await backend.subscribe([a_topic()])
    listener = listener_of(backend)
    seen = hang_first_close(backend, monkeypatch)

    direct.client_kill_filter(_type="pubsub")

    assert await eventually(lambda: seen == ["called"])
    started = time.monotonic()
    assert await eventually(lambda: listener.live.is_set() and listener.down is None, within=SECONDS)
    assert time.monotonic() - started < SECONDS
    topic = a_topic()
    subscription = await asyncio.wait_for(backend.subscribe([topic]), SECONDS)
    backend.publish(topic)
    assert await next_item(subscription) == topic


@pytest.mark.spec(LIBRARIES)
@pytest.mark.asyncio
async def test_a_close_that_never_returns_ends_at_publish_timeout(
    monkeypatch: pytest.MonkeyPatch, direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 0.5)
    backend = build(bus_url)
    await backend.subscribe([a_topic()])
    seen = hang_first_close(backend, monkeypatch)
    pool = listener_of(backend).pubsub.connection_pool
    disconnect = pool.disconnect

    async def recorded(*args: Any, **kwargs: Any) -> None:
        seen.append("disconnected")
        await disconnect(*args, **kwargs)

    monkeypatch.setattr(pool, "disconnect", recorded)

    direct.client_kill_filter(_type="pubsub")

    # Its socket closed too, though its close was cut off.
    assert await eventually(lambda: seen == ["called", "cancelled", "disconnected"], within=3)


@pytest.mark.spec(LIBRARIES)
@pytest.mark.asyncio
async def test_a_disconnect_that_never_returns_ends_at_publish_timeout(
    monkeypatch: pytest.MonkeyPatch, direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 0.5)
    backend = build(bus_url)
    await backend.subscribe([a_topic()])
    listener = listener_of(backend)
    pool = listener.pubsub.connection_pool
    disconnect = pool.disconnect
    seen: list[str] = []

    async def hanging(*args: Any, **kwargs: Any) -> None:
        if seen:
            await disconnect(*args, **kwargs)
            return
        seen.append("called")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append("cancelled")
            # The socket is closed all the same, so the run's ResourceWarning check stays quiet.
            await disconnect(*args, **kwargs)
            raise

    monkeypatch.setattr(pool, "disconnect", hanging)

    direct.client_kill_filter(_type="pubsub")

    assert await eventually(lambda: seen == ["called", "cancelled"], within=3)
    assert await eventually(lambda: listener.live.is_set() and listener.down is None)
