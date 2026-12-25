"""`PubSubBackend` with each client library forced, as a project does while both are installed."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from django_live_fragments.backends.pubsub import PubSubBackend

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.backends.pubsub import _Listener


class ValkeyPubSubBackend(PubSubBackend):
    client_library = "valkey"


class RedisPubSubBackend(PubSubBackend):
    client_library = "redis"


# The dotted path to point `LIVE_FRAGMENTS["BACKEND"]` at, per library.
FORCED = {
    "valkey": "tests.pubsub_backends.ValkeyPubSubBackend",
    "redis": "tests.pubsub_backends.RedisPubSubBackend",
}


# Event loop turns that carry a queued item into a stream's frame and on to its reader, with
# room to spare: the subscription's queue, the stream's wakeup, the reader's.
DRAIN_TURNS = 10


class InterleavingPubSubBackend(PubSubBackend):
    """A `PubSubBackend` that does what `tests.backends.InterleavingBackend` does for the state machine.

    It lists every topic published, keeps each subscription it made and whether it was
    closed, and runs what a test arms in `armed` once a connect step (`subscribe`,
    `last_published`, `last_gap`) has returned, the next time a connect reaches it. Two
    more steps are the bus's own: `reconnect`, when the listener connects again and is about
    to subscribe, and `before_subscribe`, awaited before a stream's subscribe starts.
    """

    def __init__(self) -> None:
        super().__init__()
        self.published: list[str] = []
        self.subscriptions: list[Subscription] = []
        self.closes: dict[int, int] = {}
        self.armed: dict[str, Callable[[], None]] = {}
        self.before_subscribe: Callable[[], Awaitable[None]] | None = None
        self._hooked: set[int] = set()

    def _after(self, step: str) -> None:
        if (action := self.armed.pop(step, None)) is not None:
            action()

    def publish(self, topic: str) -> None:
        self.published.append(topic)
        super().publish(topic)

    def _current_listener(self) -> _Listener:
        listener = super()._current_listener()
        if id(listener) not in self._hooked:
            self._hooked.add(id(listener))
            connect = listener._connect  # noqa: SLF001
            subscribe = listener._subscribe  # noqa: SLF001
            reconnecting = False

            async def hooked_connect(*, reconnect: bool) -> None:
                nonlocal reconnecting
                reconnecting = reconnect
                await connect(reconnect=reconnect)

            async def hooked_subscribe(
                channels: list[str], confirmed: Callable[[asyncio.Event], Awaitable[None]], *, connecting: bool = False
            ) -> None:
                if connecting and reconnecting and "reconnect" in self.armed:
                    # Whatever the listener queued so far is read as frames first, so only a
                    # REFRESH_ALL queued after the publish can cover it.
                    for _ in range(DRAIN_TURNS):
                        await asyncio.sleep(0)
                    self._after("reconnect")
                await subscribe(channels, confirmed, connecting=connecting)

            listener._connect = hooked_connect  # type: ignore[method-assign]  # noqa: SLF001
            listener._subscribe = hooked_subscribe  # type: ignore[method-assign]  # noqa: SLF001
        return listener

    async def subscribe(self, topics: list[str]) -> Subscription:
        if (action := self.before_subscribe) is not None:
            self.before_subscribe = None
            await action()
        subscription = await super().subscribe(topics)
        self.subscriptions.append(subscription)
        self.closes[id(subscription)] = 0
        close = subscription.close

        async def counted_close() -> None:
            self.closes[id(subscription)] += 1
            await close()

        subscription.close = counted_close  # type: ignore[method-assign]
        self._after("subscribe")
        return subscription

    def closed(self, subscription: Subscription) -> bool:
        return self.closes[id(subscription)] > 0

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        found = await super().last_published(topics)
        self._after("last_published")
        return found

    async def last_gap(self) -> int | None:
        gap = await super().last_gap()
        self._after("last_gap")
        return gap


class InterleavingValkeyPubSubBackend(InterleavingPubSubBackend):
    client_library = "valkey"


class InterleavingRedisPubSubBackend(InterleavingPubSubBackend):
    client_library = "redis"


INTERLEAVING = {
    "valkey": "tests.pubsub_backends.InterleavingValkeyPubSubBackend",
    "redis": "tests.pubsub_backends.InterleavingRedisPubSubBackend",
}


class UnknownLibraryPubSubBackend(PubSubBackend):
    """A `client_library` the package doesn't know, which the constructor refuses."""

    client_library = "memcached"
