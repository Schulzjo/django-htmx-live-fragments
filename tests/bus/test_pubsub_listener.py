"""`PubSubBackend`'s listener against real servers, with each client library.

How it subscribes, connects and stops (docs/spec/backends.md#the-two-backends), the one
subscription connection a process holds (docs/spec/backends.md#what-a-backend-does), the
confirmed time it keeps (docs/spec/wire-format.md#time), and the reads a connect makes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from http import HTTPStatus
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest
import redis
from django.test import AsyncClient
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import LiveFragment
from django_live_fragments import conf
from django_live_fragments.backends.base import CLOSED
from django_live_fragments.backends.base import REFRESH_ALL
from tests.pubsub_backends import FORCED
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.toxiproxy import Proxy

SECONDS = 5
CLIENTS = "backends.md#pubsubbackend-and-its-client-libraries"
BACKENDS = "backends.md#the-two-backends"
WHAT = "backends.md#what-a-backend-does"
TIME = "wire-format.md#time"
ROOT = Path(__file__).resolve().parents[2]
GAP = 1_700_000_000_123


@pytest.fixture(params=["redis", "valkey"])
def library(request: pytest.FixtureRequest) -> str:
    """The client library the backend is forced to; each test runs once per library."""
    name: str = request.param
    return name


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself, for what the test observes."""
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def build(library: str) -> Callable[[str], PubSubBackend]:
    """Builds the backend for `library` on a URL, as `get_backend()` does from the settings."""

    def built(url: str) -> PubSubBackend:
        with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": url}):
            backend: PubSubBackend = import_string(FORCED[library])()
        return backend

    return built


def hashed(topic: str) -> str:
    return hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]


def a_topic() -> str:
    return f"listener:{uuid.uuid4().hex}"


def subscription_clients(direct: redis.Redis) -> set[int]:
    """The ids of the server's subscription connections."""
    return {int(entry["id"]) for entry in direct.client_list(_type="pubsub")}


def opened_since(direct: redis.Redis, before: set[int]) -> set[int]:
    return subscription_clients(direct) - before


async def next_item(subscription: Subscription, within: float = SECONDS) -> str | object:
    return await asyncio.wait_for(subscription.queue.get(), within)


def naming(monitor: Any, direct: redis.Redis, keys: set[str]) -> list[list[str]]:
    """The commands `monitor` saw that name any of `keys`, up to now. Another client of the
    server, such as a listener that connects meanwhile, sends commands too."""
    end = uuid.uuid4().hex
    direct.echo(end)
    seen: list[list[str]] = []
    while end not in (command := monitor.next_command()["command"]):
        words = command.split(" ")
        if keys & set(words):
            seen.append(words)
    return seen


def until(condition: Callable[[], bool], within: float = SECONDS) -> bool:
    deadline = time.monotonic() + within
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    return condition()


# ---- the required tests ----


@pytest.mark.spec(CLIENTS)
@pytest.mark.required("idle subscription")
@pytest.mark.timeout(60)
@pytest.mark.asyncio
async def test_an_idle_subscription_still_delivers(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    topic = a_topic()
    before = subscription_clients(direct)
    subscription = await backend.subscribe([topic])
    (listener,) = opened_since(direct, before)

    await asyncio.sleep(30)

    # A listener that saw its connection end would have put a marker here.
    assert subscription.queue.empty()
    backend.publish(topic)
    assert await next_item(subscription) == topic
    assert opened_since(direct, before) == {listener}


@pytest.mark.spec(WHAT)
@pytest.mark.required("cross-process")
@pytest.mark.asyncio
async def test_a_publish_from_another_process_reaches_a_stream(registry: None, library: str, bus_url: str) -> None:
    topic = a_topic()
    # Defined in this process only: the command's process has no such fragment.
    type(
        "CrossProcess",
        (LiveFragment,),
        {
            "name": "xp.note",
            "template": "testapp/_note.html",
            "allowed": lambda _: True,
            "refresh_on": lambda _: [topic],
        },
    )
    given = {"BACKEND": FORCED[library], "BACKEND_URL": bus_url}
    with override_settings(LIVE_FRAGMENTS=given):
        response = await AsyncClient().get(f"/_live/stream/?f=xp.note&since={now_ms()}")
        assert response.status_code == HTTPStatus.OK
        reader = StreamReader(response)
        try:
            assert (await reader.frame()).event == "heartbeat"
            command = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "django", "refresh_topic", topic,
                cwd=ROOT,
                env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.project.settings",
                     "LF_TEST_LIVE_FRAGMENTS": json.dumps(given)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )  # fmt: skip
            _, stderr = await asyncio.wait_for(command.communicate(), 20)
            assert (command.returncode, stderr.decode()) == (0, "")

            frame = await reader.frame(within=SECONDS)
        finally:
            await reader.close()

    assert frame.event == "refresh"
    assert json.loads(frame.data or "") == ["xp.note"]


# ---- subscribing: one connection, fanned out ----


@pytest.mark.spec(WHAT)
@pytest.mark.asyncio
async def test_each_topic_reaches_every_matching_queue(build: Callable[[str], PubSubBackend], bus_url: str) -> None:
    backend = build(bus_url)
    a, b = a_topic(), a_topic()
    first = await backend.subscribe([a])
    second = await backend.subscribe([a, b])
    third = await backend.subscribe([b])

    backend.publish(a)
    assert await next_item(first) == a
    assert await next_item(second) == a

    await first.close()
    backend.publish(a)
    backend.publish(b)
    assert [await next_item(second), await next_item(second)] == [a, b]
    # b came after a, so the first and third would hold a by now.
    assert await next_item(third) == b
    assert third.queue.empty()
    assert first.queue.empty()


@pytest.mark.spec(WHAT)
@pytest.mark.asyncio
async def test_streams_share_one_subscription_connection(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    a, b, c = a_topic(), a_topic(), a_topic()
    before = subscription_clients(direct)

    subscriptions = [await backend.subscribe(topics) for topics in ([a], [a, b], [c])]

    assert len(opened_since(direct, before)) == 1
    backend.publish(c)
    assert await next_item(subscriptions[2]) == c


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_dropped_subscription_connection_is_seen(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    # With the library's retries, the client reconnects and resubscribes by itself, and
    # the listener never learns that publishes were lost in between.
    backend = build(bus_url)
    before = subscription_clients(direct)
    subscription = await backend.subscribe([a_topic()])
    (listener,) = opened_since(direct, before)

    direct.client_kill_filter(_id=str(listener))

    # The listener reconnects, and its streams catch up on what the drop lost.
    assert await next_item(subscription) is REFRESH_ALL


@pytest.mark.spec(CLIENTS)
# Each round trip of the connect takes a second, its two connections' handshakes included.
@pytest.mark.timeout(60)
@pytest.mark.asyncio
async def test_a_socket_timeout_in_the_url_doesnt_reach_the_subscription(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    bus_proxy: Proxy,
    bus_url: str,
) -> None:
    # Every reply a second late: a 0.3 s socket timeout would end the connect's reads. The
    # handshake's round trips then pass PUBLISH_TIMEOUT, which bounds each step of the connect.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 10.0)
    bus_proxy.latency(1000)
    backend = build(bus_proxy.url_for(bus_url) + "?socket_timeout=0.3")
    topic = a_topic()

    subscription = await backend.subscribe([topic])

    direct.publish(f"lf:{hashed(topic)}", "1")
    assert await next_item(subscription) == topic


# ---- connecting: in batches, live before it returns ----


@pytest.mark.spec(BACKENDS)
@pytest.mark.timeout(60)
@pytest.mark.asyncio
async def test_a_first_subscribe_of_500_000_topics_returns(build: Callable[[str], PubSubBackend], bus_url: str) -> None:
    # One SUBSCRIBE of them all passes the bus's output buffer limit for pubsub clients,
    # and the bus closes the connection before it confirms any.
    backend = build(bus_url)
    prefix = a_topic()
    topics = [f"{prefix}:{i}" for i in range(500_000)]

    subscription = await asyncio.wait_for(backend.subscribe(topics), 50)

    backend.publish(topics[-1])
    assert await next_item(subscription) == topics[-1]


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_each_batch_is_sent_after_the_one_before_is_confirmed(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[str], PubSubBackend], library: str, bus_url: str
) -> None:
    monkeypatch.setattr(conf, "SUBSCRIBE_BATCH", 3)
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    # Each SUBSCRIBE sent, as the confirmations the listener had read when it was sent.
    sent: list[tuple[int, int]] = []
    confirmed = 0
    subscribe, get_message = pubsub_class.subscribe, pubsub_class.get_message

    async def subscribing(self: Any, *channels: Any, **kwargs: Any) -> Any:
        sent.append((len(channels), confirmed))
        return await subscribe(self, *channels, **kwargs)

    async def reading(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal confirmed
        message = await get_message(self, *args, **kwargs)
        if message is not None and message["type"] == "subscribe":
            confirmed += 1
        return message

    monkeypatch.setattr(pubsub_class, "subscribe", subscribing)
    monkeypatch.setattr(pubsub_class, "get_message", reading)
    backend = build(bus_url)
    topics = [a_topic() for _ in range(7)]

    subscription = await backend.subscribe(topics)

    assert sent == [(3, 0), (3, 3), (1, 6)]
    backend.publish(topics[-1])
    assert await next_item(subscription) == topics[-1]


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_subscribe_returns_once_its_topics_are_live(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    topic = a_topic()
    # Each command reaches the bus 400 ms after it is sent; a publish straight to the bus
    # overtakes a SUBSCRIBE the listener hasn't seen confirmed.
    bus_proxy.latency(400, stream="upstream")

    subscription = await backend.subscribe([topic])
    direct.publish(f"lf:{hashed(topic)}", "1")

    assert await next_item(subscription) == topic


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_subscribe_of_a_topic_another_is_sending_returns_once_it_is_live(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    topic = a_topic()
    bus_proxy.latency(400, stream="upstream")

    both = [asyncio.ensure_future(backend.subscribe([topic])) for _ in range(2)]
    done, _ = await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
    direct.publish(f"lf:{hashed(topic)}", "1")

    assert await next_item(done.pop().result()) == topic
    await asyncio.gather(*both)


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_subscribe_behind_a_cancelled_one_of_the_same_topic_returns_once_it_is_live(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    # The first is cancelled, as CONNECT_TIMEOUT cancels it, while its SUBSCRIBE is on its way.
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    topic = a_topic()
    bus_proxy.latency(400, stream="upstream")
    sender = asyncio.ensure_future(backend.subscribe([topic]))
    await asyncio.sleep(0.05)
    waiter = asyncio.ensure_future(backend.subscribe([topic]))
    await asyncio.sleep(0.05)

    sender.cancel()
    subscription = await waiter
    direct.publish(f"lf:{hashed(topic)}", "1")

    assert await next_item(subscription) == topic


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_a_subscribe_behind_one_whose_listener_stops_raises(
    build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    topic = a_topic()
    bus_proxy.latency(400, stream="upstream")
    both = [asyncio.ensure_future(backend.subscribe([topic])) for _ in range(2)]
    await asyncio.sleep(0.1)

    listener.task.cancel()

    results = await asyncio.gather(*both, return_exceptions=True)
    assert [type(result) for result in results] == [backend._library.ConnectionError] * 2  # noqa: SLF001
    # The subscribes are woken before the listener has closed its connections.
    await asyncio.gather(listener.task, return_exceptions=True)


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_a_subscribe_raises_when_the_bus_is_unreachable(build: Callable[[str], PubSubBackend]) -> None:
    # Nothing listens on port 1: the connect is refused at once.
    backend = build("redis://127.0.0.1:1/0")

    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(backend.subscribe([a_topic()]), SECONDS)


# ---- stopping ----


@pytest.mark.spec(BACKENDS)
def test_a_subscription_of_no_topics_gets_closed_when_the_listener_stops(
    build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)

    async def subscribed() -> tuple[Subscription, Subscription]:
        # A stream whose refs have no topics: subscribed, though no channel fans out to it.
        return await backend.subscribe([]), await backend.subscribe([a_topic()])

    topicless, other = asyncio.run(subscribed())

    assert other.queue.get_nowait() is CLOSED
    assert topicless.queue.get_nowait() is CLOSED


@pytest.mark.spec(BACKENDS)
def test_the_listener_stops_when_its_loop_closes(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    a, b = a_topic(), a_topic()
    before = subscription_clients(direct)

    async def subscribed() -> tuple[Subscription, Subscription, set[int]]:
        return await backend.subscribe([a]), await backend.subscribe([b]), opened_since(direct, before)

    first, second, opened = asyncio.run(subscribed())

    assert first.queue.get_nowait() is CLOSED
    assert second.queue.get_nowait() is CLOSED
    assert len(opened) == 1
    assert until(lambda: not opened & subscription_clients(direct))

    async def delivered() -> str | object:
        subscription = await backend.subscribe([a])
        backend.publish(a)
        return await next_item(subscription)

    assert asyncio.run(delivered()) == a


@pytest.fixture
def other_loop() -> Iterator[asyncio.AbstractEventLoop]:
    """An event loop running in a thread of its own; its tasks are cancelled at the end."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    async def cancel_the_rest() -> None:
        tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    try:
        yield loop
    finally:
        asyncio.run_coroutine_threadsafe(cancel_the_rest(), loop).result(SECONDS)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(SECONDS)
        loop.close()


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_subscribe_on_another_loop_starts_a_new_listener(
    other_loop: asyncio.AbstractEventLoop, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    a, b = a_topic(), a_topic()
    elsewhere = asyncio.run_coroutine_threadsafe(backend.subscribe([a]), other_loop).result(SECONDS)

    here = await backend.subscribe([b])

    backend.publish(b)
    assert await next_item(here) == b
    backend.publish(a)
    assert asyncio.run_coroutine_threadsafe(next_item(elsewhere), other_loop).result(SECONDS) == a


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_the_listener_outlives_its_last_subscription(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    before = subscription_clients(direct)
    await (await backend.subscribe([a_topic()])).close()
    (listener,) = opened_since(direct, before)
    await asyncio.sleep(0.2)
    topic = a_topic()

    subscription = await backend.subscribe([topic])

    assert opened_since(direct, before) == {listener}
    backend.publish(topic)
    assert await next_item(subscription) == topic


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_subscribe_after_the_listener_stopped_starts_a_new_one(
    build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    first = await backend.subscribe([a_topic()])
    task = backend._listeners[asyncio.get_running_loop()].task  # noqa: SLF001
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert first.queue.get_nowait() is CLOSED
    topic = a_topic()

    subscription = await backend.subscribe([topic])

    backend.publish(topic)
    assert await next_item(subscription) == topic


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_a_subscribe_while_the_stopped_listener_closes_starts_a_new_one(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[str], PubSubBackend], library: str, bus_url: str
) -> None:
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    aclose = pubsub_class.aclose

    async def slow_close(self: Any) -> None:
        await asyncio.sleep(1)
        await aclose(self)

    monkeypatch.setattr(pubsub_class, "aclose", slow_close)
    backend = build(bus_url)
    first = await backend.subscribe([a_topic()])
    task = backend._listeners[asyncio.get_running_loop()].task  # noqa: SLF001
    task.cancel()
    assert await next_item(first) is CLOSED
    topic = a_topic()

    subscription = await backend.subscribe([topic])

    backend.publish(topic)
    assert await next_item(subscription) == topic
    await asyncio.gather(task, return_exceptions=True)


# ---- the confirmed time ----


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_the_confirmed_time_starts_with_the_connection(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    # Every reply arrives a second late: the PING was sent a second before its reply came,
    # and the connect, with its SUBSCRIBE, began at least two seconds before that. The
    # handshake's round trips then pass PUBLISH_TIMEOUT, which bounds each step of the connect.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 10.0)
    bus_proxy.latency(1000)
    backend = build(bus_proxy.url_for(bus_url))
    called = now_ms()

    await backend.subscribe([a_topic()])

    returned = now_ms()
    confirmed = backend.confirmed_time()
    assert called <= confirmed
    assert returned - 2000 < confirmed < returned - 500


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_every_publish_before_the_confirmed_time_has_arrived(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.1)
    backend = build(bus_url)
    topic = a_topic()
    subscription = await backend.subscribe([topic])

    # On the loop's thread: the listener reads nothing until this test awaits.
    backend.publish(topic)
    acked = now_ms()
    # Still blocking the loop: a confirmed time read from the clock would pass `acked` now.
    time.sleep(0.005)  # noqa: ASYNC251
    deadline = time.monotonic() + SECONDS
    while backend.confirmed_time() <= acked and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    assert backend.confirmed_time() > acked
    assert subscription.queue.get_nowait() == topic


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_the_confirmed_time_is_stamped_before_the_ping_is_sent(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    library: str,
    bus_url: str,
) -> None:
    # A publish the bus handles right after the connect's PING reaches the listener after
    # the reply; stamped after the send, the confirmed time would claim it before it came.
    pubsub_class: Any = import_module(f"{library}.asyncio.client").PubSub
    ping, get_message = pubsub_class.ping, pubsub_class.get_message
    backend = build(bus_url)
    topic = a_topic()
    acked: list[int] = []
    claimed_too_early: list[int] = []

    async def pinging(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = await ping(self, *args, **kwargs)
        if not acked:
            direct.publish(f"lf:{hashed(topic)}", "1")
            acked.append(now_ms())
            time.sleep(0.005)  # noqa: ASYNC251
        return result

    async def reading(self: Any, *args: Any, **kwargs: Any) -> Any:
        listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
        if acked and listener.confirmed is not None and listener.confirmed > acked[0]:
            queues = [s.queue for subscribed in listener.fan_out.values() for s in subscribed]
            if all(queue.empty() for queue in queues):
                claimed_too_early.append(listener.confirmed)
        return await get_message(self, *args, **kwargs)

    monkeypatch.setattr(pubsub_class, "ping", pinging)
    monkeypatch.setattr(pubsub_class, "get_message", reading)

    subscription = await backend.subscribe([topic])

    assert await next_item(subscription) == topic
    assert claimed_too_early == []


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_each_loop_reads_its_own_listeners_confirmed_time(
    other_loop: asyncio.AbstractEventLoop,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    bus_url: str,
) -> None:
    backend = build(bus_url)
    before = subscription_clients(direct)

    async def on_the_other_loop() -> int:
        await backend.last_published([a_topic()])
        return backend.confirmed_time()

    asyncio.run_coroutine_threadsafe(backend.subscribe([a_topic()]), other_loop).result(SECONDS)
    await asyncio.sleep(0.05)
    called = now_ms()
    await backend.subscribe([a_topic()])

    elsewhere = asyncio.run_coroutine_threadsafe(on_the_other_loop(), other_loop).result(SECONDS)
    await backend.last_published([a_topic()])

    # The other loop's listener answered its PING before this one connected.
    assert elsewhere < called <= backend.confirmed_time()
    assert len(opened_since(direct, before)) == len(["elsewhere", "here"])


# ---- the reads ----


@pytest.mark.spec("backends.md#what-the-bus-and-the-database-must-provide")
@pytest.mark.asyncio
async def test_last_published_reads_every_topic_in_one_mget(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    published, unknown, other = a_topic(), a_topic(), a_topic()
    backend.publish(published)
    stored = int(direct.get(f"lf:last:{hashed(published)}"))  # type: ignore[arg-type]
    keys = [f"lf:last:{hashed(topic)}" for topic in (published, unknown, other)]

    with direct.monitor() as monitor:  # type: ignore[no-untyped-call]
        assert await backend.last_published([published, unknown, other]) == {published: stored}

        sent = naming(monitor, direct, set(keys))

    assert sent == [["MGET", *keys]]


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_last_gap_is_the_stored_gap_or_none(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    direct.delete("lf:gap")
    assert await backend.last_gap() is None

    direct.set("lf:gap", GAP, ex=60)
    assert await backend.last_gap() == GAP


FRAMES = "wire-format.md#frames"
# What no stored time is: each fails one way a reader of 1 to 15 ASCII digits could go wrong.
NOT_TIMES = ["not-a-number", "", "-5", "1.5", "٣", " 7", "7\n", "1" * 16]


@pytest.fixture
def gap_restored(direct: redis.Redis) -> Iterator[None]:
    """Puts `lf:gap` back as it was: a corrupt one left behind makes every later connect refresh all."""
    stored = direct.get("lf:gap")
    ttl = direct.pttl("lf:gap")
    yield
    direct.delete("lf:gap")
    if stored is not None:
        direct.set("lf:gap", stored, px=ttl if isinstance(ttl, int) and ttl > 0 else None)


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "django_live_fragments" and record.levelno >= logging.WARNING
    ]


@pytest.mark.spec(FRAMES)
@pytest.mark.spec("settings.md#logging")
@pytest.mark.parametrize(
    "value", NOT_TIMES, ids=["text", "empty", "negative", "decimal", "arabic-digit", "space", "newline", "16-digits"]
)
@pytest.mark.usefixtures("gap_restored")
@pytest.mark.asyncio
async def test_a_stored_gap_that_is_not_a_time_reads_as_now(
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    bus_url: str,
    caplog: pytest.LogCaptureFixture,
    value: str,
) -> None:
    backend = build(bus_url)
    direct.set("lf:gap", value, ex=60)
    caplog.set_level(logging.WARNING, logger="django_live_fragments")

    before = now_ms()
    gap = await backend.last_gap()
    after = now_ms()

    assert gap is not None
    assert before <= gap <= after
    (record,) = warnings_of(caplog)
    assert record.levelno == logging.WARNING
    assert "lf:gap" in record.getMessage()


@pytest.mark.spec(FRAMES)
@pytest.mark.parametrize("value", ["7", str(GAP), "9" * 15])
@pytest.mark.usefixtures("gap_restored")
@pytest.mark.asyncio
async def test_a_stored_gap_of_1_to_15_digits_is_read_as_it_is(
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    bus_url: str,
    caplog: pytest.LogCaptureFixture,
    value: str,
) -> None:
    backend = build(bus_url)
    direct.set("lf:gap", value, ex=60)
    caplog.set_level(logging.WARNING, logger="django_live_fragments")

    assert await backend.last_gap() == int(value)
    assert warnings_of(caplog) == []


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_a_stored_last_time_that_is_not_a_time_reads_as_now(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    backend = build(bus_url)
    corrupt, real, absent = a_topic(), a_topic(), a_topic()
    direct.set(f"lf:last:{hashed(corrupt)}", "not-a-number", ex=60)
    direct.set(f"lf:last:{hashed(real)}", GAP, ex=60)
    caplog.set_level(logging.WARNING, logger="django_live_fragments")

    before = now_ms()
    published = await backend.last_published([corrupt, real, absent])
    after = now_ms()

    assert set(published) == {corrupt, real}
    assert before <= published[corrupt] <= after
    assert published[real] == GAP
    (record,) = warnings_of(caplog)
    assert f"lf:last:{hashed(corrupt)}" in record.getMessage()


@pytest.mark.spec(FRAMES)
@pytest.mark.spec("stream.md#stream-lifecycle")
@pytest.mark.asyncio
async def test_a_corrupt_gap_makes_a_connect_refresh_all_not_503(
    direct: redis.Redis, registry: None, library: str, bus_url: str, gap_restored: None
) -> None:
    topic = a_topic()
    type(
        "CorruptGap",
        (LiveFragment,),
        {
            "name": "gap.note",
            "template": "testapp/_note.html",
            "allowed": lambda _: True,
            "refresh_on": lambda _: [topic],
        },
    )
    with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": bus_url}):
        # Once the listener is up: a listener that finds no `lf:alive` writes a gap of its own.
        warm = await AsyncClient().get(f"/_live/stream/?f=gap.note&since={now_ms()}")
        await StreamReader(warm).close()
        direct.set("lf:gap", "not-a-number", ex=60)

        response = await AsyncClient().get(f"/_live/stream/?f=gap.note&since={now_ms()}")
        assert response.status_code == HTTPStatus.OK
        reader = StreamReader(response)
        try:
            frames = [await reader.frame(), await reader.frame(within=SECONDS)]
        finally:
            await reader.close()

    assert [frame.event for frame in frames] == ["heartbeat", "refresh-all"]


@pytest.mark.spec(CLIENTS)
@pytest.mark.asyncio
async def test_a_read_on_a_connection_the_server_closed_is_sent_once_more(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    # What a server's `timeout`, or a proxy, does to a command connection that idles.
    backend = build(bus_url)
    topic = a_topic()
    # Subscribed first, so the listener's connection is a pubsub client and survives the kill.
    await backend.subscribe([topic])
    before = {int(entry["id"]) for entry in direct.client_list(_type="normal")}
    await backend.last_published([topic])
    (opened,) = {int(entry["id"]) for entry in direct.client_list(_type="normal")} - before
    direct.client_kill_filter(_id=str(opened))

    backend.publish(topic)
    assert topic in await backend.last_published([topic])
