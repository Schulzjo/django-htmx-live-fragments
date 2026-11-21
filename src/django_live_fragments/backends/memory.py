"""`MemoryBackend`: one process, no bus (docs/spec/backends.md#the-two-backends)."""

import asyncio
import logging
import threading
import time
from collections.abc import Callable

from django_live_fragments import conf
from django_live_fragments.backends.base import Backend
from django_live_fragments.backends.base import Subscription

logger = logging.getLogger("django_live_fragments")


def _now_ms() -> int:
    return int(time.time() * 1000)


class _MemorySubscription(Subscription):
    def __init__(
        self,
        topics: set[str],
        loop: asyncio.AbstractEventLoop,
        forget: Callable[["_MemorySubscription"], None],
    ) -> None:
        super().__init__()
        self.topics = topics
        self.loop = loop
        self._forget = forget

    def deliver(self, topic: str) -> None:
        self._put(topic)

    async def close(self) -> None:
        self._forget(self)


class MemoryBackend(Backend):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscriptions: dict[str, set[_MemorySubscription]] = {}
        # A topic never read again stays here: bounded by one development process's topics.
        self._published: dict[str, int] = {}
        self._created = _now_ms()

    def publish(self, topic: str) -> None:
        # The stamp and the fan-out share the lock, so a subscribe running at the same
        # time either receives this topic or, registered after, reads its time.
        with self._lock:
            self._published[topic] = _now_ms()
            subscriptions = list(self._subscriptions.get(topic, ()))
        delivered = False
        for subscription in subscriptions:
            try:
                subscription.loop.call_soon_threadsafe(subscription.deliver, topic)
            except RuntimeError:  # its event loop has closed: nothing waits on it
                self._forget(subscription)
            else:
                delivered = True
        if not delivered and conf.debug():
            logger.warning("Publish to %r reached no subscriber.", topic)

    async def subscribe(self, topics: list[str]) -> Subscription:
        # No await between counting the topics and returning: a cancelled subscribe never ran.
        subscription = _MemorySubscription(set(topics), asyncio.get_running_loop(), self._forget)
        with self._lock:
            for topic in subscription.topics:
                self._subscriptions.setdefault(topic, set()).add(subscription)
        return subscription

    def _forget(self, subscription: _MemorySubscription) -> None:
        with self._lock:
            for topic in subscription.topics:
                subscribed = self._subscriptions.get(topic)
                if subscribed is not None:
                    subscribed.discard(subscription)
                    if not subscribed:
                        del self._subscriptions[topic]

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        oldest = _now_ms() - int(conf.LAST_PUBLISHED_TTL * 1000)
        found = {}
        with self._lock:
            for topic in topics:
                published = self._published.get(topic)
                if published is None:
                    continue
                if published < oldest:
                    del self._published[topic]
                else:
                    found[topic] = published
        return found

    async def last_gap(self) -> int | None:
        # A restart loses every time, and one process has no clock skew or slow send.
        return self._created - int(conf.CATCH_UP_MARGIN * 1000)

    def confirmed_time(self) -> int:
        return _now_ms()
