"""The interface every backend implements (docs/spec/backends.md#interface).

Times are in milliseconds.
"""

import asyncio
from abc import ABC
from abc import abstractmethod

from django_live_fragments.conf import QUEUE_SIZE

# Markers are objects, not strings, so no topic can be mistaken for one.
REFRESH_ALL = object()  # catch-up is impossible: refresh everything
CLOSED = object()  # the listener stopped: the subscription is dead


class Subscription:
    """The topics that fired for one stream, or a marker, in a bounded queue."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str | object] = asyncio.Queue(maxsize=QUEUE_SIZE)

    async def close(self) -> None:
        """Stop delivering to this subscription. Never raises; may be called again."""

    def _put(self, item: str | object) -> None:
        # Called on the queue's event loop. A full queue is emptied and gets REFRESH_ALL.
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(REFRESH_ALL)


class Backend(ABC):
    @abstractmethod
    def publish(self, topic: str) -> None:
        """Record the topic's time, then send it. Sync, safe from any thread."""

    @abstractmethod
    async def subscribe(self, topics: list[str]) -> Subscription:
        """Return once the subscription is live; one that raises or is cancelled counts no topic."""

    @abstractmethod
    async def last_published(self, topics: list[str]) -> dict[str, int]:
        """The topics' last-published times; a topic missing from the result is unknown."""

    @abstractmethod
    async def last_gap(self) -> int | None:
        """The time of the last bus gap; None when none is recorded."""

    @abstractmethod
    def confirmed_time(self) -> int:
        """A time before which every publish has reached this process."""
