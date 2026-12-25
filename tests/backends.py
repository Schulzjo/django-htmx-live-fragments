"""Backends the tests point `LIVE_FRAGMENTS["BACKEND"]` at."""

import asyncio
import math
import threading
import time
from collections import defaultdict
from typing import TYPE_CHECKING
from typing import ClassVar

from django_live_fragments.backends import memory
from django_live_fragments.backends.base import REFRESH_ALL
from django_live_fragments.backends.base import Backend
from django_live_fragments.backends.base import Subscription
from django_live_fragments.backends.memory import MemoryBackend

if TYPE_CHECKING:
    from collections.abc import Callable


class RecordingBackend(MemoryBackend):
    """A `MemoryBackend` that also lists every topic it was asked to publish."""

    def __init__(self) -> None:
        super().__init__()
        self.published: list[str] = []

    def publish(self, topic: str) -> None:
        self.published.append(topic)
        super().publish(topic)


class BusError(Exception):
    """What a client library raises when the bus is down: like theirs, not an `OSError`."""


class RaisingBackend(MemoryBackend):
    """A backend whose bus is down: every publish raises."""

    def publish(self, topic: str) -> None:
        msg = "the bus is down"
        raise BusError(msg)


class SlowBackend(MemoryBackend):
    """A backend slow to build, so that callers racing to build it overlap."""

    built = 0
    _count = threading.Lock()

    def __init__(self) -> None:
        time.sleep(0.05)
        with SlowBackend._count:
            SlowBackend.built += 1
        super().__init__()


class NotMemoryBackend(Backend):
    """A backend that isn't a `MemoryBackend`, for the deploy check; it is never built."""

    def publish(self, topic: str) -> None:
        raise NotImplementedError

    async def subscribe(self, topics: list[str]) -> Subscription:
        raise NotImplementedError

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        raise NotImplementedError

    async def last_gap(self) -> int | None:
        raise NotImplementedError

    def confirmed_time(self) -> int:
        raise NotImplementedError


class TrackingBackend(MemoryBackend):
    """A `MemoryBackend` that keeps each subscription it made, its topics, and counts their `close()` calls."""

    def __init__(self) -> None:
        super().__init__()
        self.subscriptions: list[Subscription] = []
        self.subscribed: list[list[str]] = []
        self.closes: dict[int, int] = {}

    async def subscribe(self, topics: list[str]) -> Subscription:
        subscription = await super().subscribe(topics)
        self.subscriptions.append(subscription)
        self.subscribed.append(list(topics))
        self.closes[id(subscription)] = 0
        close = subscription.close

        async def counted_close() -> None:
            self.closes[id(subscription)] += 1
            await close()

        subscription.close = counted_close  # type: ignore[method-assign]
        return subscription

    def closed(self, subscription: Subscription) -> bool:
        return self.closes[id(subscription)] > 0


class InterleavingBackend(RecordingBackend, TrackingBackend):
    """A `TrackingBackend` that lists every topic published, and runs what a test arms inside a connect.

    `armed` maps a connect step (`subscribe`, `last_published`, `last_gap`) to a call made
    once that step has returned, the next time a connect reaches it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.armed: dict[str, Callable[[], None]] = {}

    def _after(self, step: str) -> None:
        if (action := self.armed.pop(step, None)) is not None:
            action()

    async def subscribe(self, topics: list[str]) -> Subscription:
        subscription = await super().subscribe(topics)
        self._after("subscribe")
        return subscription

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        found = await super().last_published(topics)
        self._after("last_published")
        return found

    async def last_gap(self) -> int | None:
        gap = await super().last_gap()
        self._after("last_gap")
        return gap


def restart_listener(backend: TrackingBackend) -> int:
    """`REFRESH_ALL` into every open subscription, on its event loop; returns how many.

    What a bus listener does once it has subscribed every topic again after a reconnect
    (docs/spec/backends.md#the-two-backends): `MemoryBackend` has no listener to restart.
    """
    restarted = 0
    for subscription in backend.subscriptions:
        if backend.closed(subscription):
            continue
        assert isinstance(subscription, memory._MemorySubscription)  # noqa: SLF001
        subscription.loop.call_soon_threadsafe(subscription._put, REFRESH_ALL)  # noqa: SLF001
        restarted += 1
    return restarted


class FailingClockBackend(TrackingBackend):
    """A `TrackingBackend` whose `confirmed_time()` raises after the connect, as a broken backend might."""

    def __init__(self) -> None:
        super().__init__()
        self.read_at_connect = False

    def confirmed_time(self) -> int:
        if not self.read_at_connect:
            self.read_at_connect = True
            return super().confirmed_time()
        msg = "the clock is broken"
        raise BusError(msg)


def publish_at(backend: MemoryBackend, topic: str, ms: int) -> None:
    """Publish `topic` stamped `ms`, as a publisher whose clock read `ms` would."""
    # The stamp is the publisher's clock, which MemoryBackend reads from its module.
    real = memory._now_ms  # noqa: SLF001
    memory._now_ms = lambda: ms  # noqa: SLF001
    try:
        backend.publish(topic)
    finally:
        memory._now_ms = real  # noqa: SLF001


class ClockBackend(TrackingBackend):
    """A `TrackingBackend` whose confirmed time and last bus gap the test sets; no gap at first."""

    def __init__(self) -> None:
        super().__init__()
        self.clock = 1
        self.gap: int | None = None

    def confirmed_time(self) -> int:
        return self.clock

    async def last_gap(self) -> int | None:
        return self.gap


class LateReadBackend(TrackingBackend):
    """Publishes `LATE_TOPIC` just after reading the last-published times: a publish the read missed."""

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        found = await super().last_published(topics)
        self.publish(LATE_TOPIC)
        return found


LATE_TOPIC = "topic-late-77d0"


class ConnectFaultBackend(TrackingBackend):
    """A `TrackingBackend` whose connect steps stall or fail, as on a stalled or unreachable bus.

    `delays` maps a step to the seconds it waits before running (`math.inf`: it never
    returns), `raises` names the steps that raise; a test patches both on the class.
    """

    delays: ClassVar[dict[str, float]] = {}
    raises: ClassVar[frozenset[str]] = frozenset()

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        # Each step's event is set when the step starts.
        self.reached: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)
        # What happened when, in time.monotonic() (the event loop's clock): a slow connect's timeline.
        self.marks: list[tuple[str, float]] = []

    async def _step(self, name: str) -> None:
        self.marks.append((f"{name} started", time.monotonic()))
        self.calls.append(name)
        self.reached[name].set()
        delay = self.delays.get(name, 0)
        try:
            if math.isinf(delay):
                await asyncio.Event().wait()
            elif delay:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self.marks.append((f"{name} cancelled", time.monotonic()))
            raise
        if name in self.raises:
            msg = f"{name} failed: the bus is down"
            raise BusError(msg)

    async def subscribe(self, topics: list[str]) -> Subscription:
        await self._step("subscribe")
        return await super().subscribe(topics)

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        await self._step("last_published")
        return await super().last_published(topics)

    async def last_gap(self) -> int | None:
        await self._step("last_gap")
        return await super().last_gap()


class StampingBackend(MemoryBackend):
    """A `MemoryBackend` that also keeps when each publish began, in ms since the epoch."""

    def __init__(self) -> None:
        super().__init__()
        self.stamped: list[tuple[str, float]] = []

    def publish(self, topic: str) -> None:
        self.stamped.append((topic, time.time() * 1000))
        super().publish(topic)


def memory_backend_factory() -> memory.MemoryBackend:
    """A factory function as `BACKEND`: it isn't a class, and what it returns is a `Backend`."""
    return memory.MemoryBackend()
