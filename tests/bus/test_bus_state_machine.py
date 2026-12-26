"""The randomised state test against a real bus: the state machine of `tests/test_state_machine.py`
with `PubSubBackend` and its listener.

See docs/spec/acceptance.md#randomised-state-testing. The bus job runs it with Hypothesis's
budget for every server and library; the nightly workflow runs it against Redis with the
`nightly` profile's (`tests/conftest.py`). Restarting the listener drops its subscription
connection, so the real listener reconnects and sends `REFRESH_ALL`. Two steps more than the
memory machine's reach the listener's own windows: a publish while it reconnects, and a
stream that ends just before another subscribes, while its UNSUBSCRIBE is still pending.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING
from typing import ClassVar
from unittest import mock

import hypothesis
import pytest
import redis
from hypothesis import strategies as st
from hypothesis.stateful import precondition
from hypothesis.stateful import rule
from hypothesis.stateful import run_state_machine_as_test

from django_live_fragments import conf
from django_live_fragments import stream
from django_live_fragments.backends import pubsub
from django_live_fragments.backends.pubsub import PubSubBackend
from tests.pubsub_backends import INTERLEAVING
from tests.pubsub_backends import InterleavingPubSubBackend
from tests.sse import TIMEOUT
from tests.test_state_machine import RANDOMISED
from tests.test_state_machine import TOPICS
from tests.test_state_machine import Page
from tests.test_state_machine import Stream
from tests.test_state_machine import StreamMachine
from tests.test_state_machine import fragments  # noqa: F401  # the machine's fragments, a fixture
from tests.toxiproxy import SECONDS

if TYPE_CHECKING:
    from django_live_fragments.backends.base import Subscription

# The prefix of the topics only the machine's own subscriptions hear: one per barrier.
BARRIER = "sm-barrier"
# Seconds per example the test allows, measured at about 0.15 s, plus time for a shrink.
SECONDS_PER_EXAMPLE = 1.0
SHRINK_SECONDS = 120
# PUBLISH_TIMEOUT here. The machine checks that every publish the bus takes arrives, not how fast.
# At the package's 2 s, a longer pause of the server ends a publish, as it should: `refresh()`
# logs it and the refresh may be lost, which the machine takes for a fault.
PUBLISH_WITHIN = 5 * TIMEOUT

# The active profile's budget: Hypothesis's own in the bus job, `nightly`'s in the nightly workflow.
SETTINGS = hypothesis.settings(
    stateful_step_count=50,
    # A step waits for the bus: its time says nothing about the code.
    deadline=None,
    suppress_health_check=[hypothesis.HealthCheck.too_slow],
)


class BusStreamMachine(StreamMachine):
    """The stream machine on a bus server, its clock the publisher's, the listener's and the stream's."""

    clocked = (pubsub, stream)
    # The bus server and the client library, which the test sets on a subclass.
    url: ClassVar[str]
    library: ClassVar[str]

    def __init__(self) -> None:
        super().__init__({"BACKEND": INTERLEAVING[self.library], "BACKEND_URL": self.url})
        assert isinstance(self.backend, InterleavingPubSubBackend)
        self.bus = self.backend
        # The stamps and the gap an earlier example left would be in this one's future, and
        # turn every catch-up into refresh-all; the marker is set, as on a bus that has been up.
        with redis.Redis.from_url(self.url, socket_timeout=SECONDS) as direct:
            direct.flushdb()
            direct.set("lf:alive", 1)
        self.barriers = 0
        # Each open stream's subscription, by the stream's id.
        self.subscription_of: dict[int, Subscription] = {}

    async def open_stream(self, page: Page, url: str, last_id: str | None = None) -> Stream:
        before = len(self.bus.subscriptions)
        opened = await super().open_stream(page, url, last_id)
        (self.subscription_of[id(opened)],) = self.bus.subscriptions[before:]
        return opened

    def restart_backend(self) -> None:
        """The listener's subscription connection drops; the listener reconnects by itself.

        Dropped on this side: a listener whose streams have no topics has subscribed nothing,
        and the server lists its connection as an ordinary client's.
        """
        connection = self.bus._listeners[self.loop].pubsub.connection  # noqa: SLF001
        # None, or closing, while the listener already reconnects: it sends REFRESH_ALL anyway.
        if connection is not None and connection._writer is not None:  # noqa: SLF001
            connection._writer.transport.abort()  # noqa: SLF001

    @rule(topic=st.sampled_from(TOPICS))
    def arm_next_reconnect(self, topic: str) -> None:
        """The listener's next reconnect meets a publish to `topic` before it subscribes again.

        No stream hears it: only the `REFRESH_ALL` after the reconnect covers it.
        """
        self.bus.armed["reconnect"] = lambda: self.publish_elsewhere(topic)

    @precondition(lambda self: bool(self.connected()))
    @rule(data=st.data())
    def arm_drop_before_next_subscribe(self, data: st.DataObject) -> None:
        """A page's stream ends just before the next connect subscribes, as on a reload.

        The UNSUBSCRIBE of a topic it alone held is then still pending when the connect
        subscribes the same topic.
        """
        page = self.draw_page(data, self.connected())

        async def drop() -> None:
            if (old := page.stream) is None:
                return
            page.last_id = old.last_id
            page.stream = None
            # Its subscription closed before the loop turns again, so the UNSUBSCRIBE task
            # hasn't run when the connect subscribes, as when it waits behind another
            # subscribe for the bus; the stream's own close follows.
            old.task.cancel()
            await self.subscription_of.pop(id(old)).close()

        self.bus.before_subscribe = drop

    async def settle(self) -> None:
        """Return once a topic of its own, subscribed and then published, has arrived while the listener is live.

        The listener reads one connection, in order, so every earlier publish is in the
        queues by then, and a reconnect puts its `REFRESH_ALL` there before it is live.
        Each barrier has its own topic, so a late arrival can't pass for another's.
        """
        listener = self.bus._current_listener()  # noqa: SLF001
        lost = self.bus._library.ConnectionError  # noqa: SLF001
        async with asyncio.timeout(5 * TIMEOUT):
            while True:
                await listener.live.wait()
                self.barriers += 1
                topic = f"{BARRIER}:{self.barriers}"
                try:
                    # Past the tracking wrapper, so it is none of a page's subscriptions.
                    barrier = await PubSubBackend.subscribe(self.bus, [topic])
                except lost:
                    # A connection the server ended before the listener noticed.
                    continue
                try:
                    # Past the recording wrapper: the machine's publish, not a page's.
                    PubSubBackend.publish(self.bus, topic)
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(TIMEOUT):
                            while await barrier.queue.get() != topic:
                                pass
                        if listener.live.is_set():
                            return
                finally:
                    await barrier.close()


@pytest.mark.spec(RANDOMISED)
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("fragments")
@pytest.mark.timeout(SHRINK_SECONDS + SECONDS_PER_EXAMPLE * SETTINGS.max_examples)
def test_the_stream_converges_on_a_bus_under_any_interleaving(bus_url: str, bus_library: str) -> None:
    class OnThisBus(BusStreamMachine):
        url = bus_url
        library = bus_library

    with mock.patch.object(conf, "PUBLISH_TIMEOUT", PUBLISH_WITHIN):
        run_state_machine_as_test(OnThisBus, settings=SETTINGS)
