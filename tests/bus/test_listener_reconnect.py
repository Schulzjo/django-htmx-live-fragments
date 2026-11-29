"""`PubSubBackend`'s listener once it loses the bus, against real servers, with each client library.

It reconnects on a new `PubSub` and sends `REFRESH_ALL` (docs/spec/backends.md#the-two-backends),
checks `lf:alive` and records the last bus gap (docs/spec/stream.md#stream-lifecycle), and logs
the loss and the reconnect once each (docs/spec/settings.md#logging). It notices a connection
that stopped answering by its `PING`s, and each step of its connect has a deadline
(docs/spec/backends.md#pubsubbackend-and-its-client-libraries). The same faults against two
workers are in tests/bus/test_bus_faults.py and tests/bus/test_bus_stalls.py.
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import logging
import re
import time
import uuid
import warnings
from importlib import import_module
from typing import TYPE_CHECKING
from typing import Any

import pytest
import redis
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import conf
from django_live_fragments.backends import pubsub
from django_live_fragments.backends.base import REFRESH_ALL
from tests.pubsub_backends import FORCED
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.toxiproxy import Proxy

SECONDS = 5
# Time for every failed attempt of an outage and the connect after it, with FAST_BACKOFF.
RECONNECT_SECONDS = 10
FAST_BACKOFF = (0.05, 0.2)
# The reconnect's INFO line names its time to a tenth of a second, from when the loss was seen.
LOGGED_WITHIN = 0.5
BACKENDS = "backends.md#the-two-backends"
CLIENTS = "backends.md#pubsubbackend-and-its-client-libraries"
INTERFACE = "backends.md#interface"
LIFECYCLE = "stream.md#stream-lifecycle"
TIME = "wire-format.md#time"


@pytest.fixture(params=["redis", "valkey"])
def library(request: pytest.FixtureRequest) -> str:
    """The client library the backend is forced to; each test runs once per library."""
    name: str = request.param
    return name


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself, for what the test observes and the faults it injects."""
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def build(library: str, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], PubSubBackend]:
    """Builds the backend for `library` on a URL, its listener trying again within a fraction of a second."""
    monkeypatch.setattr(conf, "RECONNECT_BACKOFF", FAST_BACKOFF)

    def built(url: str) -> PubSubBackend:
        with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": url}):
            backend: PubSubBackend = import_string(FORCED[library])()
        return backend

    return built


def hashed(topic: str) -> str:
    return hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]


def a_topic() -> str:
    return f"reconnect:{uuid.uuid4().hex}"


def subscription_clients(direct: redis.Redis) -> set[int]:
    """The ids of the server's subscription connections."""
    return {int(entry["id"]) for entry in direct.client_list(_type="pubsub")}


def opened_since(direct: redis.Redis, before: set[int]) -> set[int]:
    return subscription_clients(direct) - before


def numsub(direct: redis.Redis, topic: str) -> int:
    return int(direct.pubsub_numsub(f"lf:{hashed(topic)}")[0][1])


async def next_item(subscription: Subscription, within: float = SECONDS) -> str | object:
    return await asyncio.wait_for(subscription.queue.get(), within)


async def eventually(condition: Callable[[], bool], within: float = SECONDS) -> bool:
    deadline = time.monotonic() + within
    while not condition() and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    return condition()


def kill(direct: redis.Redis, client: int) -> None:
    """Ends one connection from the server's side, as a server restart or a dropped path does."""
    assert direct.client_kill_filter(_id=str(client)) == 1


class Sent:
    """What the backend's listener has sent, in order: its subscription's commands and the command client's."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, library: str) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.recording = True
        client: Any = import_module(f"{library}.asyncio")
        # `Redis` names valkey-py's `Valkey` too, as the backend builds its command client.
        pubsub_class, redis_class = client.client.PubSub, client.Redis
        subscribe, ping, execute = pubsub_class.subscribe, pubsub_class.ping, redis_class.execute_command

        # Each recorded once it was sent: a command that fails on a connection the bus closed
        # is sent once more.
        async def subscribing(this: Any, *channels: Any, **kwargs: Any) -> Any:
            result = await subscribe(this, *channels, **kwargs)
            self._record("SUBSCRIBE")
            return result

        async def pinging(this: Any, *args: Any, **kwargs: Any) -> Any:
            result = await ping(this, *args, **kwargs)
            self._record("PING")
            return result

        async def executing(this: Any, *args: Any, **kwargs: Any) -> Any:
            result = await execute(this, *args, **kwargs)
            # The command and its key: a value or an expiry is the test's to read on the bus.
            self._record(*(str(arg) for arg in args[:2]))
            return result

        monkeypatch.setattr(pubsub_class, "subscribe", subscribing)
        monkeypatch.setattr(pubsub_class, "ping", pinging)
        monkeypatch.setattr(redis_class, "execute_command", executing)

    def _record(self, *command: str) -> None:
        if self.recording:
            self.commands.append(command)

    def take(self) -> list[tuple[str, ...]]:
        taken, self.commands = self.commands, []
        return taken


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, library: str) -> Sent:
    """What the listener sends from now on, with `library`."""
    return Sent(monkeypatch, library)


# ---- reconnecting ----


@pytest.mark.spec(BACKENDS)
@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_dropped_connection_reconnects_and_sends_refresh_all(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    a, b = a_topic(), a_topic()
    before = subscription_clients(direct)
    first = await backend.subscribe([a])
    second = await backend.subscribe([b])
    (old,) = opened_since(direct, before)

    kill(direct, old)

    assert await next_item(first) is REFRESH_ALL
    assert await next_item(second) is REFRESH_ALL
    backend.publish(a)
    backend.publish(b)
    assert await next_item(first) == a
    assert await next_item(second) == b
    # A PubSub that connected again by itself would leave a second subscription connection.
    (new,) = opened_since(direct, before)
    assert new != old


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_subscription_of_no_topics_gets_refresh_all_after_a_reconnect(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    before = subscription_clients(direct)
    # A stream whose refs have no topics: subscribed, though no channel fans out to it.
    topicless = await backend.subscribe([])
    other = await backend.subscribe([a_topic()])
    (old,) = opened_since(direct, before)

    kill(direct, old)

    assert await next_item(other) is REFRESH_ALL
    assert await next_item(topicless) is REFRESH_ALL


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_closed_subscription_gets_nothing_after_a_reconnect(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    before = subscription_clients(direct)
    # Of no topics, so only the listener's own count of what it serves can still name it.
    gone = await backend.subscribe([])
    await gone.close()
    other = await backend.subscribe([a_topic()])
    (old,) = opened_since(direct, before)

    kill(direct, old)

    assert await next_item(other) is REFRESH_ALL
    assert gone.queue.empty()


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_an_unsubscribe_sent_as_the_connection_drops_opens_no_connection_behind_the_listener(
    build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    with warnings.catch_warnings(record=True) as caught:
        # A socket its owner drops unclosed warns when it is collected.
        warnings.simplefilter("always", ResourceWarning)
        for attempt in range(3):
            kept = await backend.subscribe([a_topic()])
            gone = await backend.subscribe([a_topic()])
            listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
            # Its UNSUBSCRIBE is scheduled, and goes out on the connection dropped in the same turn.
            await gone.close()
            listener.pubsub.connection._writer.transport.abort()  # noqa: SLF001

            assert await next_item(kept) is REFRESH_ALL, attempt
            await kept.close()
            gc.collect()

    unclosed = [str(warning.message) for warning in caught if "StreamWriter" in str(warning.message)]
    assert not unclosed, unclosed


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_reconnect_after_a_connect_starts_again_at_once(
    monkeypatch: pytest.MonkeyPatch, direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    asked: list[int] = []
    delay = pubsub._reconnect_delay  # noqa: SLF001

    def recorded(attempt: int) -> float:
        asked.append(attempt)
        return delay(attempt)

    monkeypatch.setattr(pubsub, "_reconnect_delay", recorded)
    backend = build(bus_url)
    before = subscription_clients(direct)
    subscription = await backend.subscribe([a_topic()])

    for _ in range(2):
        (listener,) = opened_since(direct, before)
        kill(direct, listener)
        assert await next_item(subscription) is REFRESH_ALL

    assert asked == [0, 0]


@pytest.mark.spec(BACKENDS)
@pytest.mark.timeout(90)
@pytest.mark.asyncio
async def test_a_reconnect_of_500_000_topics_subscribes_in_batches_on_a_new_pubsub(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    # A PubSub that reconnects resubscribes every channel it knows in one SUBSCRIBE, which
    # passes the bus's output buffer limit for pubsub clients: the bus closes it at once.
    backend = build(bus_url)
    prefix = a_topic()
    topics = [f"{prefix}:{i}" for i in range(500_000)]
    before = subscription_clients(direct)
    subscription = await asyncio.wait_for(backend.subscribe(topics), 50)
    (old,) = opened_since(direct, before)

    kill(direct, old)

    assert await next_item(subscription, within=60) is REFRESH_ALL
    (new,) = opened_since(direct, before)
    assert new != old
    backend.publish(topics[-1])
    assert await next_item(subscription) == topics[-1]


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_subscribe_in_flight_when_the_connection_drops_raises_and_counts_no_topic(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    before = subscription_clients(direct)
    keeper = await backend.subscribe([a_topic()])
    (listener,) = opened_since(direct, before)
    topic = a_topic()
    # Its SUBSCRIBE reaches the bus a second after it is sent, after the connection ended.
    bus_proxy.latency(1000, stream="upstream")
    pending = asyncio.ensure_future(backend.subscribe([topic]))
    await asyncio.sleep(0.2)

    kill(direct, listener)
    bus_proxy.heal()

    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(pending, SECONDS)
    assert await next_item(keeper, within=RECONNECT_SECONDS) is REFRESH_ALL
    assert numsub(direct, topic) == 0


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_subscribe_waiting_behind_one_in_flight_when_the_connection_drops_raises(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    # The second waits for the first's SUBSCRIBE to be confirmed. Sent on the new PubSub
    # once that one raised, its own would wait for a confirmation only the connect reads,
    # while the connect waits for it: the listener would never come back.
    backend = build(bus_proxy.url_for(bus_url))
    before = subscription_clients(direct)
    keeper = await backend.subscribe([a_topic()])
    (listener,) = opened_since(direct, before)
    bus_proxy.latency(1000, stream="upstream")
    first = asyncio.ensure_future(backend.subscribe([a_topic()]))
    await asyncio.sleep(0.1)
    second = asyncio.ensure_future(backend.subscribe([a_topic()]))
    await asyncio.sleep(0.1)

    kill(direct, listener)
    bus_proxy.heal()

    results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), SECONDS)
    assert [type(result) for result in results] == [backend._library.ConnectionError] * 2  # noqa: SLF001
    assert await next_item(keeper, within=RECONNECT_SECONDS) is REFRESH_ALL
    topic = a_topic()
    subscription = await asyncio.wait_for(backend.subscribe([topic]), SECONDS)
    backend.publish(topic)
    assert await next_item(subscription) == topic


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_subscribe_sent_on_the_replaced_pubsub_leaves_no_subscription_behind(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    library: str,
    bus_url: str,
) -> None:
    # A PubSub closed by the loss has no connection; a SUBSCRIBE sent on it afterwards, as
    # one whose send was under way, takes a new one from its pool and subscribes there.
    backend = build(bus_url)
    before = subscription_clients(direct)
    keeper = await backend.subscribe([a_topic()])
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    (old,) = opened_since(direct, before)
    topic = a_topic()
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    subscribe = pubsub_class.subscribe

    async def late(this: Any, *channels: Any, **kwargs: Any) -> Any:
        if f"lf:{hashed(topic)}" in (str(channel) for channel in channels):
            kill(direct, old)
            assert await eventually(lambda: listener.pubsub is not this)
        return await subscribe(this, *channels, **kwargs)

    monkeypatch.setattr(pubsub_class, "subscribe", late)

    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(backend.subscribe([topic]), SECONDS)
    assert await next_item(keeper, within=RECONNECT_SECONDS) is REFRESH_ALL
    await asyncio.sleep(0.5)
    assert numsub(direct, topic) == 0
    assert len(opened_since(direct, before)) == 1


@pytest.mark.spec(INTERFACE)
@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_subscribe_cancelled_in_its_send_on_the_replaced_pubsub_leaves_no_subscription_behind(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    library: str,
    bus_url: str,
) -> None:
    # The SUBSCRIBE is written on the replaced PubSub, and the stream's CONNECT_TIMEOUT
    # cancels the subscribe before its send returns.
    backend = build(bus_url)
    before = subscription_clients(direct)
    keeper = await backend.subscribe([a_topic()])
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    (old,) = opened_since(direct, before)
    topic = a_topic()
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    subscribe = pubsub_class.subscribe

    async def late(this: Any, *channels: Any, **kwargs: Any) -> Any:
        if f"lf:{hashed(topic)}" not in (str(channel) for channel in channels):
            return await subscribe(this, *channels, **kwargs)
        kill(direct, old)
        assert await eventually(lambda: listener.pubsub is not this)
        result = await subscribe(this, *channels, **kwargs)
        await asyncio.sleep(30)
        return result

    monkeypatch.setattr(pubsub_class, "subscribe", late)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(backend.subscribe([topic]), 1)
    assert await next_item(keeper, within=RECONNECT_SECONDS) is REFRESH_ALL
    await asyncio.sleep(0.5)
    assert numsub(direct, topic) == 0
    assert len(opened_since(direct, before)) == 1


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_send_that_fails_after_the_loss_leaves_no_connection_open(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    library: str,
    bus_url: str,
) -> None:
    # redis-py reconnects a connection whose command failed before it raises, also one its
    # PubSub gave back to the pool when the loss closed it: only closing the pool closes that
    # one. valkey-py doesn't reconnect it, so its run of this test passes either way.
    backend = build(bus_url)
    before = subscription_clients(direct)
    keeper = await backend.subscribe([a_topic()])
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    started_on = listener.pubsub
    (old,) = opened_since(direct, before)
    channel = f"lf:{hashed(topic := a_topic())}"
    connection_class: Any = import_module(f"{library}.asyncio.connection").AbstractConnection
    send_command = connection_class.send_command
    failed: list[Any] = []

    async def failing(this: Any, *args: Any, **kwargs: Any) -> Any:
        if not failed and args and str(args[0]).upper() == "SUBSCRIBE" and channel in map(str, args):
            failed.append(this)
            kill(direct, old)
            assert await eventually(lambda: listener.pubsub is not started_on)
            message = "lost while sending"
            raise backend._library.ConnectionError(message)  # noqa: SLF001
        return await send_command(this, *args, **kwargs)

    monkeypatch.setattr(connection_class, "send_command", failing)

    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(backend.subscribe([topic]), SECONDS)
    assert await next_item(keeper, within=RECONNECT_SECONDS) is REFRESH_ALL
    (connection,) = failed
    assert not connection.is_connected


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_subscribe_while_the_listener_is_down_raises_then_returns_once_it_is_back(
    build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    keeper = await backend.subscribe([a_topic()])
    topic = a_topic()
    bus_proxy.down()
    await asyncio.sleep(0.3)

    # At once, not after the stream's CONNECT_TIMEOUT: the bus is unreachable.
    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(backend.subscribe([topic]), 1)

    bus_proxy.up()
    assert await next_item(keeper, within=RECONNECT_SECONDS) is REFRESH_ALL
    subscription = await asyncio.wait_for(backend.subscribe([topic]), SECONDS)
    backend.publish(topic)
    assert await next_item(subscription) == topic


@pytest.mark.spec(TIME)
@pytest.mark.timeout(60)
@pytest.mark.asyncio
async def test_the_confirmed_time_after_a_reconnect_is_from_the_new_connection(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    build: Callable[[str], PubSubBackend],
    bus_proxy: Proxy,
    bus_url: str,
) -> None:
    # Every command held a second before it reaches the bus: the listener gives the
    # connection up with a PING unanswered, stamped before the loss.
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.2)
    caplog.set_level(logging.WARNING, logger="django_live_fragments")
    backend = build(bus_proxy.url_for(bus_url))
    subscription = await backend.subscribe([a_topic()])
    bus_proxy.latency(1000, stream="upstream")

    assert await eventually(lambda: bool(caplog.records))
    lost = now_ms()
    bus_proxy.heal()

    assert await next_item(subscription, within=RECONNECT_SECONDS) is REFRESH_ALL
    assert backend.confirmed_time() >= lost


# ---- the marker and the last bus gap ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_each_connect_checks_the_marker_and_a_reconnect_records_the_gap(
    sent: Sent, direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    direct.set("lf:alive", 1)
    direct.delete("lf:gap")
    backend = build(bus_proxy.url_for(bus_url))
    subscription = await backend.subscribe([a_topic()])
    # A first connect that finds the marker records no gap.
    assert direct.get("lf:gap") is None
    assert sent.take() == [("SUBSCRIBE",), ("GET", "lf:alive"), ("PING",)]

    # Down for a second: a gap stamped when the connection was lost would be that much early.
    bus_proxy.down()
    await asyncio.sleep(1)
    sent.take()
    back = now_ms()
    bus_proxy.up()

    assert await next_item(subscription, within=RECONNECT_SECONDS) is REFRESH_ALL
    sent.recording = False
    gap = int(direct.get("lf:gap") or 0)
    assert back <= gap <= now_ms()
    ttl = conf.LAST_PUBLISHED_TTL * 1000
    assert ttl - RECONNECT_SECONDS * 1000 < direct.pttl("lf:gap") <= ttl
    # The connect that succeeded; an attempt that failed may have sent a SUBSCRIBE before it.
    assert sent.take()[-4:] == [("SUBSCRIBE",), ("GET", "lf:alive"), ("SET", "lf:gap"), ("PING",)]


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_a_connect_after_a_failed_first_connect_records_the_gap(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    # A worker that starts during an outage: publishes made in it recorded no time either.
    direct.set("lf:alive", 1)
    direct.delete("lf:gap")
    backend = build(bus_proxy.url_for(bus_url))
    bus_proxy.down()
    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(backend.subscribe([a_topic()]), SECONDS)
    back = now_ms()
    bus_proxy.up()

    deadline = time.monotonic() + RECONNECT_SECONDS
    while True:
        try:
            await asyncio.wait_for(backend.subscribe([a_topic()]), SECONDS)
            break
        except backend._library.ConnectionError:  # noqa: SLF001
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)

    assert back <= int(direct.get("lf:gap") or 0) <= now_ms()


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_a_connect_that_finds_no_marker_records_a_gap_then_sets_it(
    sent: Sent, direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    direct.delete("lf:alive", "lf:gap")
    backend = build(bus_url)
    called = now_ms()

    await backend.subscribe([a_topic()])

    # In this order, so that a listener that finds the marker finds the gap too, and the
    # gap is there before any subscribe returns.
    assert sent.take() == [("SUBSCRIBE",), ("GET", "lf:alive"), ("SET", "lf:gap"), ("SET", "lf:alive"), ("PING",)]
    assert called <= int(direct.get("lf:gap") or 0) <= now_ms()
    assert direct.get("lf:alive") == b"1"
    assert direct.pttl("lf:alive") == -1


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_a_reconnect_checks_the_marker_again(
    sent: Sent, direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    direct.set("lf:alive", 1)
    backend = build(bus_url)
    before = subscription_clients(direct)
    subscription = await backend.subscribe([a_topic()])
    (listener,) = opened_since(direct, before)
    # What a bus that lost its data while this listener was away looks like.
    direct.delete("lf:alive")
    sent.take()

    kill(direct, listener)

    assert await next_item(subscription, within=RECONNECT_SECONDS) is REFRESH_ALL
    assert sent.take() == [("SUBSCRIBE",), ("GET", "lf:alive"), ("SET", "lf:gap"), ("SET", "lf:alive"), ("PING",)]
    assert direct.get("lf:alive") == b"1"


# ---- liveness ----

# Twice the LIVENESS_INTERVAL the tests below set, with room for a loaded runner, and far
# from the PUBLISH_TIMEOUT they set.
NOTICED_WITHIN = 2.0


def warned(caplog: pytest.LogCaptureFixture) -> bool:
    return any(record.levelno == logging.WARNING for record in caplog.records)


@pytest.mark.spec(CLIENTS)
@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_ping_without_a_reply_within_liveness_interval_reconnects(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    build: Callable[[str], PubSubBackend],
    bus_proxy: Proxy,
    bus_url: str,
) -> None:
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.3)
    # Far from LIVENESS_INTERVAL: a loss noticed by a step's deadline instead takes 3 s.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 3.0)
    caplog.set_level(logging.WARNING, logger="django_live_fragments")
    backend = build(bus_proxy.url_for(bus_url))
    topic = a_topic()
    subscription = await backend.subscribe([topic])

    stalled = time.monotonic()
    bus_proxy.stall()
    assert await eventually(lambda: warned(caplog), within=2 * RECONNECT_SECONDS)
    noticed = time.monotonic() - stalled
    bus_proxy.heal()

    # Within two intervals of the stall: the PING after it goes unanswered for one.
    assert noticed < NOTICED_WITHIN
    assert await next_item(subscription, within=RECONNECT_SECONDS) is REFRESH_ALL
    backend.publish(topic)
    assert await next_item(subscription) == topic


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_reply_later_than_liveness_interval_counts_as_none(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.3)
    backend = build(bus_proxy.url_for(bus_url))
    subscription = await backend.subscribe([a_topic()])

    # Every reply 450 ms late: later than one interval, so never two PINGs unanswered at once.
    bus_proxy.latency(450)

    assert await next_item(subscription, within=RECONNECT_SECONDS) is REFRESH_ALL


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_reply_that_came_while_the_loop_was_busy_counts(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    library: str,
    bus_url: str,
) -> None:
    # A worker's loop can be busy past the interval while the reply sits unread in the socket.
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.2)
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    ping = pubsub_class.ping
    busy = [0.5] * 3

    async def pinging(this: Any, *args: Any, **kwargs: Any) -> Any:
        result = await ping(this, *args, **kwargs)
        if busy:
            # Run once the listener waits for the reply: the loop blocked past two intervals.
            asyncio.get_running_loop().call_soon(time.sleep, busy.pop())
        return result

    backend = build(bus_url)
    before = subscription_clients(direct)
    subscription = await backend.subscribe([a_topic()])
    (listener,) = opened_since(direct, before)
    monkeypatch.setattr(pubsub_class, "ping", pinging)

    assert await eventually(lambda: not busy)
    await asyncio.sleep(1)

    assert subscription.queue.empty()
    assert opened_since(direct, before) == {listener}


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_ping_whose_send_never_finishes_reconnects(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[str], PubSubBackend], library: str, bus_url: str
) -> None:
    # A PING never sent brings no reply either.
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.3)
    # Far from LIVENESS_INTERVAL: a send bounded by PUBLISH_TIMEOUT instead takes 10 s.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 10.0)
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    ping = pubsub_class.ping
    held: list[float] = []

    async def never_sent(this: Any, *args: Any, **kwargs: Any) -> Any:
        if not held:
            held.append(time.monotonic())
            await asyncio.Event().wait()
        return await ping(this, *args, **kwargs)

    backend = build(bus_url)
    subscription = await backend.subscribe([a_topic()])
    monkeypatch.setattr(pubsub_class, "ping", never_sent)

    assert await next_item(subscription, within=2 * RECONNECT_SECONDS) is REFRESH_ALL
    assert time.monotonic() - held[0] < NOTICED_WITHIN


# ---- the connect's deadlines ----

# Each step of the connect, and a hook that keeps it from ever finishing the first time.
STEPS = ["open", "send", "later-send", "confirmations", "marker", "gap", "marker-write", "ping"]


def hold_first(monkeypatch: pytest.MonkeyPatch, library: str, step: str) -> list[str]:
    """Hooks `step` of the listener's connect so that its first use never finishes; returns
    a list that names the step once that has happened."""
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    redis_class: Any = import_module(f"{library}.asyncio").Redis
    held: list[str] = []
    calls: list[object] = []
    owner, name, nth = {
        "open": (pubsub_class, "connect", 1),
        "send": (pubsub_class, "subscribe", 1),
        "later-send": (pubsub_class, "subscribe", 2),
        "confirmations": (pubsub_class, "get_message", 1),
        "marker": (redis_class, "execute_command", ("GET", "lf:alive")),
        "gap": (redis_class, "execute_command", ("SET", "lf:gap")),
        "marker-write": (redis_class, "execute_command", ("SET", "lf:alive")),
        "ping": (pubsub_class, "ping", 1),
    }[step]
    original = getattr(owner, name)

    async def hooked(this: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        due = tuple(str(arg) for arg in args[:2]) == nth if isinstance(nth, tuple) else len(calls) == nth
        if due and not held:
            held.append(step)
            if step == "ping":
                # Never sent, so its reply never comes.
                return None
            await asyncio.Event().wait()
        return await original(this, *args, **kwargs)

    monkeypatch.setattr(owner, name, hooked)
    return held


async def subscribe_once_back(backend: PubSubBackend, topics: list[str]) -> Subscription:
    """`subscribe`, tried again while the listener is still reconnecting."""
    deadline = time.monotonic() + RECONNECT_SECONDS
    while True:
        try:
            return await asyncio.wait_for(backend.subscribe(topics), SECONDS)
        except backend._library.ConnectionError:  # noqa: SLF001
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)


@pytest.mark.spec(CLIENTS)
@pytest.mark.parametrize("step", STEPS)
@pytest.mark.asyncio
async def test_each_step_of_the_connect_fails_after_publish_timeout(
    step: str,
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    bus_url: str,
) -> None:
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 0.5)
    # Far from PUBLISH_TIMEOUT: a step bounded by the wrong one waits a minute.
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 60.0)
    # Two batches, so that the second batch's send is a step too.
    monkeypatch.setattr(conf, "SUBSCRIBE_BATCH", 2)
    if step in {"gap", "marker-write"}:
        direct.delete("lf:alive")
    # Built before its listener starts, which the first subscribe does.
    backend = build(bus_url)
    held = hold_first(monkeypatch, backend._library.__name__, step)  # noqa: SLF001
    topics = [a_topic() for _ in range(4)]

    started = time.monotonic()
    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(backend.subscribe(topics), 3 * SECONDS)
    took = time.monotonic() - started

    assert held == [step]
    assert took < 3  # noqa: PLR2004 - PUBLISH_TIMEOUT, 0.5 s, and LIVENESS_INTERVAL's minute
    # The failed connect counts as one, and the listener tries again.
    subscription = await subscribe_once_back(backend, topics)
    backend.publish(topics[-1])
    item = await next_item(subscription)
    if item is REFRESH_ALL:
        # Subscribed while the next attempt was under way: a reconnect, which sends
        # refresh-all to every subscription.
        item = await next_item(subscription)
    assert item == topics[-1]


# Each step of a connect, and the call it starts with: the bus command, or the first call.
SLOWED = {
    "open": ("PubSub", "connect", None),
    "confirmations": ("PubSub", "get_message", None),
    "marker": ("Redis", "execute_command", "GET lf:alive"),
    "gap": ("Redis", "execute_command", "SET lf:gap"),
    "marker-write": ("Redis", "execute_command", "SET lf:alive"),
    "ping": ("PubSub", "ping", None),
}


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_each_step_of_the_connect_has_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    library: str,
    bus_url: str,
) -> None:
    # Every step takes 60% of PUBLISH_TIMEOUT: each is in time, and no two together are.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 2.0)
    direct.delete("lf:alive")
    classes: dict[str, Any] = {
        "PubSub": import_module(f"{library}.asyncio.client").PubSub,
        "Redis": import_module(f"{library}.asyncio").Redis,
    }
    slowed: list[str] = []

    def slow(owner: Any, name: str) -> None:
        original = getattr(owner, name)

        async def hooked(this: Any, *args: Any, **kwargs: Any) -> Any:
            command = " ".join(str(arg) for arg in args[:2])
            for step, (on, called, which) in SLOWED.items():
                if classes[on] is owner and called == name and which in {None, command} and step not in slowed:
                    slowed.append(step)
                    await asyncio.sleep(0.6 * conf.PUBLISH_TIMEOUT)
            return await original(this, *args, **kwargs)

        monkeypatch.setattr(owner, name, hooked)

    for on, called in {(on, called) for on, called, _ in SLOWED.values()}:
        slow(classes[on], called)
    backend = build(bus_url)

    # The first connect: one that failed would make this subscribe raise.
    await asyncio.wait_for(backend.subscribe([a_topic()]), 30)

    assert sorted(slowed) == sorted(SLOWED)


@pytest.mark.spec(CLIENTS)
@pytest.mark.timeout(60)
@pytest.mark.asyncio
async def test_confirmations_that_keep_arriving_may_take_longer_than_publish_timeout(
    monkeypatch: pytest.MonkeyPatch, sent: Sent, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 0.5)
    # What the bus sends arrives 100 bytes every 10 ms: one batch of 300 confirmations,
    # about 65 bytes each, takes about 2 s, with one arriving every few milliseconds.
    bus_proxy.slice(100, 10)
    backend = build(bus_proxy.url_for(bus_url))

    started = time.monotonic()
    await asyncio.wait_for(backend.subscribe([a_topic() for _ in range(300)]), 30)

    assert time.monotonic() - started > 2 * conf.PUBLISH_TIMEOUT
    # One connect: a failed one would have raised, or sent the batch again.
    assert sent.take().count(("SUBSCRIBE",)) == 1


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_while_the_bus_doesnt_answer_the_confirmed_time_stops(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    # The stall is noticed within a second, and every attempt in it fails after half a second.
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.2)
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 0.5)
    backend = build(bus_proxy.url_for(bus_url))
    subscription = await backend.subscribe([a_topic()])

    stalled = now_ms()
    bus_proxy.stall()
    seen = []
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        seen.append(backend.confirmed_time())
        await asyncio.sleep(0.05)
    healed = now_ms()
    bus_proxy.heal()

    assert max(seen) <= stalled
    assert await next_item(subscription, within=RECONNECT_SECONDS) is REFRESH_ALL
    assert backend.confirmed_time() >= healed


# ---- logging ----


@pytest.mark.spec("settings.md#logging")
@pytest.mark.asyncio
async def test_the_loss_is_logged_once_per_outage_and_the_reconnect_once(
    caplog: pytest.LogCaptureFixture, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    caplog.set_level(logging.INFO, logger="django_live_fragments")
    backend = build(bus_proxy.url_for(bus_url))
    subscription = await backend.subscribe([a_topic()])
    outages = []

    for _ in range(2):
        # Many attempts fail in a second and a half, each after at most FAST_BACKOFF's cap.
        bus_proxy.down()
        started = time.monotonic()
        await asyncio.sleep(1.5)
        bus_proxy.up()
        assert await next_item(subscription, within=RECONNECT_SECONDS) is REFRESH_ALL
        outages.append(time.monotonic() - started)

    records = [record for record in caplog.records if record.name == "django_live_fragments"]
    assert [record.levelno for record in records] == [logging.WARNING, logging.INFO] * 2
    for record, outage in zip(records[1::2], outages, strict=True):
        message = record.getMessage()
        assert "refresh-all" in message
        found = re.search(r"(\d+(?:\.\d+)?) s\b", message)
        assert found is not None, message
        assert abs(float(found[1]) - outage) < LOGGED_WITHIN
