"""Backends the publishing tests point `LIVE_FRAGMENTS["BACKEND"]` at."""

import threading
import time

from django_live_fragments.backends.base import Backend
from django_live_fragments.backends.base import Subscription
from django_live_fragments.backends.memory import MemoryBackend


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
    """A `MemoryBackend` that keeps each subscription it made and counts their `close()` calls."""

    def __init__(self) -> None:
        super().__init__()
        self.subscriptions: list[Subscription] = []
        self.closes: dict[int, int] = {}

    async def subscribe(self, topics: list[str]) -> Subscription:
        subscription = await super().subscribe(topics)
        self.subscriptions.append(subscription)
        self.closes[id(subscription)] = 0
        close = subscription.close

        async def counted_close() -> None:
            self.closes[id(subscription)] += 1
            await close()

        subscription.close = counted_close  # type: ignore[method-assign]
        return subscription

    def closed(self, subscription: Subscription) -> bool:
        return self.closes[id(subscription)] > 0


class FailingClockBackend(TrackingBackend):
    """A `TrackingBackend` whose `confirmed_time()` raises, as a broken backend might."""

    def confirmed_time(self) -> int:
        msg = "the clock is broken"
        raise BusError(msg)
