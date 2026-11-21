"""The backend interface, and `MemoryBackend`: one process, no bus."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.test import override_settings

from django_live_fragments import conf
from django_live_fragments.backends import base
from django_live_fragments.backends import memory

if TYPE_CHECKING:
    from collections.abc import Callable

NOW_MS = 1_800_000_000_000


class Clock:
    """Stands in for `memory._now_ms`: the time in ms, set by the test."""

    def __init__(self, ms: int = NOW_MS) -> None:
        self.ms = ms

    def __call__(self) -> int:
        return self.ms


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(memory, "_now_ms", clock)
    return clock


def _drain(subscription: base.Subscription) -> list[object]:
    items = []
    while not subscription.queue.empty():
        items.append(subscription.queue.get_nowait())
    return items


async def _settle() -> None:
    # A publish reaches a queue through call_soon_threadsafe: one loop turn later.
    for _ in range(3):
        await asyncio.sleep(0)


def _no_subscriber_lines(records: list[logging.LogRecord], topic: str) -> list[logging.LogRecord]:
    return [r for r in records if r.name == "django_live_fragments" and topic in r.getMessage()]


@pytest.mark.spec("backends.md#interface")
def test_backend_is_abstract() -> None:
    methods = ["publish", "subscribe", "last_published", "last_gap", "confirmed_time"]

    with pytest.raises(TypeError):
        base.Backend()  # type: ignore[abstract]
    for missing in methods:
        partial = type("Partial", (base.Backend,), {m: lambda self: None for m in methods if m != missing})
        with pytest.raises(TypeError, match=missing):
            partial()
    assert isinstance(memory.MemoryBackend(), base.Backend)


@pytest.mark.spec("backends.md#interface")
def test_markers_are_distinct_objects_not_strings() -> None:
    assert base.REFRESH_ALL is not base.CLOSED
    assert not isinstance(base.REFRESH_ALL, str)
    assert not isinstance(base.CLOSED, str)


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_a_publish_reaches_each_subscription_of_its_topic() -> None:
    backend = memory.MemoryBackend()
    first = await backend.subscribe(["a", "b"])
    second = await backend.subscribe(["a"])
    other = await backend.subscribe(["c"])

    backend.publish("a")
    backend.publish("b")
    await _settle()

    assert _drain(first) == ["a", "b"]
    assert _drain(second) == ["a"]
    assert _drain(other) == []


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_a_publish_from_a_thread_wakes_a_waiting_subscription() -> None:
    backend = memory.MemoryBackend()
    subscription = await backend.subscribe(["a"])
    # Nothing but the publish may wake the loop: joining the thread from it would.
    publisher = threading.Timer(0.05, backend.publish, ("a",))
    publisher.start()
    started = time.monotonic()

    assert await asyncio.wait_for(subscription.queue.get(), 2.0) == "a"
    assert time.monotonic() - started < 1.0
    publisher.join()


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
@pytest.mark.parametrize("moment", ["stamp", "hand-over"])
async def test_a_subscribe_during_a_publish_sees_it_live_or_in_its_read(
    moment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = memory.MemoryBackend()
    first = await backend.subscribe(["a"])
    lock: threading.Lock = vars(backend)["_lock"]
    publisher = threading.current_thread()
    seen: list[tuple[bool, bool]] = []

    def connect_in_another_thread() -> None:
        async def connect() -> None:
            late = await backend.subscribe(["a"])
            times = await backend.last_published(["a"])
            await _settle()
            seen.append(("a" in times, not late.queue.empty()))

        asyncio.run(connect())

    connecting = threading.Thread(target=connect_in_another_thread)

    def connect_now() -> None:
        # A stream connects at this moment of the publish. While the publish holds the
        # lock, the connect waits for it; joining here would deadlock.
        if threading.current_thread() is publisher and not connecting.ident:
            connecting.start()
            if not lock.locked():
                connecting.join()

    if moment == "stamp":
        stamp: Callable[[], int] = vars(memory)["_now_ms"]

        def connect_while_stamping() -> int:
            connect_now()
            return stamp()

        monkeypatch.setattr(memory, "_now_ms", connect_while_stamping)
    else:
        loop: asyncio.AbstractEventLoop = vars(first)["loop"]
        hand_over = loop.call_soon_threadsafe

        def connect_while_handing_over(*args: Any) -> asyncio.Handle:
            connect_now()
            return hand_over(*args)

        monkeypatch.setattr(loop, "call_soon_threadsafe", connect_while_handing_over)
    backend.publish("a")
    connecting.join(timeout=5.0)

    assert len(seen) == 1
    assert any(seen[0]), "the connect neither received the publish nor read its time"


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_topics_are_counted_per_subscription() -> None:
    backend = memory.MemoryBackend()
    twice = await backend.subscribe(["a", "a"])
    other = await backend.subscribe(["a"])

    backend.publish("a")
    await _settle()
    assert _drain(twice) == ["a"]
    assert _drain(other) == ["a"]

    await twice.close()
    backend.publish("a")
    await _settle()
    assert _drain(twice) == []
    assert _drain(other) == ["a"]


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_close_never_raises_and_may_be_called_again(caplog: pytest.LogCaptureFixture) -> None:
    backend = memory.MemoryBackend()
    subscription = await backend.subscribe(["a"])

    await subscription.close()
    await subscription.close()
    with override_settings(DEBUG=True), caplog.at_level(logging.WARNING, "django_live_fragments"):
        backend.publish("a")
    await _settle()

    assert _drain(subscription) == []
    assert len(_no_subscriber_lines(caplog.records, "'a'")) == 1


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_a_cancelled_subscribe_leaves_no_topic_counted(caplog: pytest.LogCaptureFixture) -> None:
    backend = memory.MemoryBackend()
    task = asyncio.create_task(backend.subscribe(["a"]))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    with override_settings(DEBUG=True), caplog.at_level(logging.WARNING, "django_live_fragments"):
        backend.publish("a")

    assert len(_no_subscriber_lines(caplog.records, "'a'")) == 1


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_an_overflowing_queue_holds_one_refresh_all() -> None:
    backend = memory.MemoryBackend()
    full = await backend.subscribe(["a"])
    overflowing = await backend.subscribe(["b"])

    for _ in range(conf.QUEUE_SIZE):
        backend.publish("a")
    for _ in range(conf.QUEUE_SIZE + 1):
        backend.publish("b")
    await _settle()

    assert full.queue.maxsize == conf.QUEUE_SIZE
    assert _drain(full) == ["a"] * conf.QUEUE_SIZE
    assert _drain(overflowing) == [base.REFRESH_ALL]


@pytest.mark.spec("backends.md#interface")
@pytest.mark.asyncio
async def test_last_published_is_the_publish_time_in_ms(clock: Clock) -> None:
    backend = memory.MemoryBackend()
    subscription = await backend.subscribe(["a"])

    backend.publish("a")
    clock.ms += 250
    backend.publish("b")
    assert await asyncio.wait_for(subscription.queue.get(), 2.0) == "a"

    assert await backend.last_published(["a", "b", "never"]) == {"a": NOW_MS, "b": NOW_MS + 250}


@pytest.mark.spec("backends.md#the-two-backends")
@pytest.mark.asyncio
async def test_last_published_forgets_after_the_ttl(clock: Clock) -> None:
    backend = memory.MemoryBackend()
    ttl_ms = int(conf.LAST_PUBLISHED_TTL * 1000)
    backend.publish("a")

    clock.ms = NOW_MS + ttl_ms - 1
    assert await backend.last_published(["a"]) == {"a": NOW_MS}
    clock.ms = NOW_MS + ttl_ms + 1
    assert await backend.last_published(["a"]) == {}


@pytest.mark.spec("backends.md#the-two-backends")
@pytest.mark.asyncio
async def test_last_gap_is_the_creation_less_the_margin(clock: Clock) -> None:
    backend = memory.MemoryBackend()
    clock.ms += 60_000

    assert await backend.last_gap() == NOW_MS - int(conf.CATCH_UP_MARGIN * 1000)


@pytest.mark.spec("backends.md#the-two-backends")
def test_confirmed_time_is_the_current_time(clock: Clock) -> None:
    backend = memory.MemoryBackend()
    clock.ms += 1234

    assert backend.confirmed_time() == NOW_MS + 1234


@pytest.mark.spec("backends.md#the-two-backends")
@pytest.mark.spec("settings.md#logging")
@pytest.mark.required("no subscriber")
@pytest.mark.asyncio
async def test_in_debug_a_publish_to_no_subscriber_warns(caplog: pytest.LogCaptureFixture) -> None:
    backend = memory.MemoryBackend()
    await backend.subscribe(["listened"])

    with caplog.at_level(logging.DEBUG, "django_live_fragments"):
        with override_settings(DEBUG=True):
            backend.publish("room:7")
            backend.publish("listened")
        backend.publish("quiet:debug-off")

    lines = [r for r in caplog.records if r.name == "django_live_fragments"]
    assert [(r.levelno, "'room:7'" in r.getMessage()) for r in lines] == [(logging.WARNING, True)]


def test_a_publish_skips_a_subscription_whose_loop_closed() -> None:
    backend = memory.MemoryBackend()
    asyncio.run(backend.subscribe(["a"]))

    async def live() -> object:
        subscription = await backend.subscribe(["a"])
        backend.publish("a")
        return await asyncio.wait_for(subscription.queue.get(), 2.0)

    assert asyncio.run(live()) == "a"
