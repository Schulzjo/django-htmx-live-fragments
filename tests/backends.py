"""Backends the publishing tests point `LIVE_FRAGMENTS["BACKEND"]` at."""

import threading
import time

from django_live_fragments.backends.memory import MemoryBackend


class RecordingBackend(MemoryBackend):
    """A `MemoryBackend` that also lists every topic it was asked to publish."""

    def __init__(self) -> None:
        super().__init__()
        self.published: list[str] = []

    def publish(self, topic: str) -> None:
        self.published.append(topic)
        super().publish(topic)


class RaisingBackend(MemoryBackend):
    """A backend whose bus is down: every publish raises."""

    def publish(self, topic: str) -> None:
        msg = "the bus is down"
        raise ConnectionError(msg)


class SlowBackend(MemoryBackend):
    """A backend slow to build, so that callers racing to build it overlap."""

    built = 0
    _count = threading.Lock()

    def __init__(self) -> None:
        time.sleep(0.05)
        with SlowBackend._count:
            SlowBackend.built += 1
        super().__init__()
