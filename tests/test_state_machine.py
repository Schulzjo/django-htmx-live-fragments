"""The randomised state test: the stream under any interleaving of connects, publishes and faults.

See docs/spec/acceptance.md#randomised-state-testing. A Hypothesis state machine drives
the stream view through `AsyncClient`, on an event loop of its own that keeps streams
open across steps, against `MemoryBackend`. It publishes through `refresh()` in real
transactions, so `on_commit` runs or is discarded as it does in production. Time is a
clock the machine moves, so catch-up's margin and expiry are reached in milliseconds of
real time. The fragments touch no database. tests/bus/test_bus_state_machine.py runs the
same machine against `PubSubBackend` on a real bus.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from dataclasses import field
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import Protocol
from typing import cast
from unittest import mock
from urllib.parse import urlencode

import hypothesis
import pytest
from django.db import transaction
from django.test import AsyncClient
from django.test import override_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine
from hypothesis.stateful import invariant
from hypothesis.stateful import precondition
from hypothesis.stateful import rule
from hypothesis.stateful import run_state_machine_as_test

from django_live_fragments import LiveFragment
from django_live_fragments import conf
from django_live_fragments import refresh
from django_live_fragments import stream
from django_live_fragments.backends import get_backend
from django_live_fragments.backends import memory
from tests.backends import InterleavingBackend
from tests.backends import restart_listener
from tests.sse import TIMEOUT
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Coroutine
    from types import ModuleType

    from django_live_fragments.backends.base import Subscription
    from tests.sse import Frame

RANDOMISED = "acceptance.md#randomised-state-testing"

URL = "/_live/stream/"
# The topics each key of `sm.item` subscribes; key 5 subscribes none.
TOPICS_OF_KEY = {1: ["sm-red"], 2: ["sm-green"], 3: ["sm-red", "sm-green"], 4: ["sm-blue"], 5: []}
# The refs a stream subscribes, and their topics.
SUBSCRIBED = {f"sm.item:{key}": topics for key, topics in TOPICS_OF_KEY.items()}
# allowed() false: skipped.
SKIPPED = "sm.hidden"
# allowed() raises: failed, and the stream holds its id.
RAISING = "sm.broken"
REFS = (*SUBSCRIBED, SKIPPED, RAISING)
# The last one no ref subscribes.
TOPICS = ("sm-red", "sm-green", "sm-blue", "sm-unheard")
MAX_PAGES = 3
# The connect's steps after which a publish or a restart can land (InterleavingBackend).
CONNECT_STEPS = ("subscribe", "last_published", "last_gap")
# Seconds the clock moves: within the margin, past it, and past LAST_PUBLISHED_TTL.
PAUSES = (0.001, 1.0, conf.CATCH_UP_MARGIN + 1, 4 * conf.CATCH_UP_MARGIN, conf.LAST_PUBLISHED_TTL + 60)
# Event loop turns with nothing in flight after which the loop counts as quiet. Once a
# stream has sent its first frame, every delivery runs on the loop alone and takes three:
# the backend's callback, the stream's wakeup, the reader's. No clock is involved.
QUIET_TURNS = 10
# How long a reader waits for its next frame: longer than the test may run.
READ_FOREVER = 3600.0

SETTINGS = hypothesis.settings(
    max_examples=150,
    stateful_step_count=50,
    # A step waits for a thread hop on every connect: its time says nothing about the code.
    deadline=None,
    suppress_health_check=[hypothesis.HealthCheck.too_slow],
)


class FragmentCodeError(Exception):
    """What the raising fragment's own code raises."""


class RolledBackError(Exception):
    """Raised out of `atomic()` to roll it back, as a failing view would."""


@pytest.fixture
def fragments(registry: None) -> None:
    class Item(LiveFragment):
        name = "sm.item"
        template = "unused.html"
        key_type = int

        def allowed(self) -> bool:
            return True

        def refresh_on(self) -> list[str]:
            assert self.key is not None
            return TOPICS_OF_KEY[int(self.key)]

    class Hidden(LiveFragment):
        name = SKIPPED
        template = "unused.html"

        def allowed(self) -> bool:
            return False

    class Broken(LiveFragment):
        name = RAISING
        template = "unused.html"

        def allowed(self) -> bool:
            msg = "the fragment's code failed"
            raise FragmentCodeError(msg)


class Interleaving(Protocol):
    """What the machine needs of its backend, as `InterleavingBackend` provides it."""

    armed: dict[str, Callable[[], None]]
    published: list[str]
    subscriptions: list[Subscription]

    def publish(self, topic: str) -> None: ...

    def closed(self, subscription: Subscription) -> bool: ...


class Stream:
    """One open stream, read in the background into its page's frames."""

    def __init__(self, reader: StreamReader, sink: list[Frame]) -> None:
        self.reader = reader
        self.sink = sink
        # EventSource's last event id: the last `id:` it read.
        self.last_id: str | None = None
        self.opened = asyncio.Event()
        self.task = asyncio.ensure_future(self._read())

    async def _read(self) -> None:
        with contextlib.suppress(EOFError):
            while True:
                frame = await self.reader.frame(within=READ_FOREVER)
                if frame.id is not None:
                    self.last_id = frame.id
                self.sink.append(frame)
                self.opened.set()

    async def close(self) -> None:
        """Leave, as a client does: the read in progress is cancelled inside the body."""
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task


@dataclass
class Page:
    refs: list[str]
    # The URL its stream was opened with, which EventSource repeats when it retries.
    url: str = ""
    stream: Stream | None = None
    # The last id while it has no stream: what its reconnect sends as `Last-Event-ID`.
    last_id: str | None = None
    # The refs a committed publish (or a restart) owes a refresh, not yet seen refreshed, each
    # with how many frames had been read when it was last owed: only a later frame covers it.
    owed: dict[str, int] = field(default_factory=dict)
    # The frames its streams have read since the last check.
    frames: list[Frame] = field(default_factory=list)

    def subscribed(self, topic: str | None = None) -> set[str]:
        """Its refs a stream subscribes, or those of them on `topic`."""
        return {ref for ref in self.refs if ref in SUBSCRIBED and (topic is None or topic in SUBSCRIBED[ref])}

    def owe(self, refs: set[str]) -> None:
        for ref in refs:
            self.owed[ref] = len(self.frames)

    def refreshed(self, after: int) -> set[str]:
        """The refs the frames read from index `after` on refreshed: every ref after a `refresh-all`."""
        refs: set[str] = set()
        for frame in self.frames[after:]:
            if frame.event == "refresh-all":
                return set(self.refs)
            if frame.event == "refresh":
                refs.update(json.loads(frame.data or "[]"))
        return refs

    def missed(self) -> set[str]:
        """The owed refs no frame read since they were owed has refreshed."""
        return {ref for ref, after in self.owed.items() if ref not in self.refreshed(after)}


def fail_after_publishing(topic: str) -> None:
    with transaction.atomic():
        refresh(topic)
        raise RolledBackError


def stream_url(refs: list[str], since: str) -> str:
    return f"{URL}?{urlencode([*(('f', ref) for ref in refs), ('since', since)])}"


class StreamMachine(RuleBasedStateMachine):
    """Pages that connect, hand over, drop and reconnect, while topics are published or rolled back."""

    # The modules whose `_now_ms` reads the wall clock: the publisher's and the stream's.
    clocked: ClassVar[tuple[ModuleType, ...]] = (memory, stream)

    def __init__(self, live_fragments: dict[str, object] | None = None) -> None:
        super().__init__()
        # The publisher's and the stream's clock, in milliseconds: set before the backend notes its start.
        self.clock = now_ms()
        self.clocks = [mock.patch.object(module, "_now_ms", self.now) for module in self.clocked]
        for clock in self.clocks:
            clock.start()
        # A new settings object each example, so get_backend() builds a fresh backend.
        self.live = override_settings(
            LIVE_FRAGMENTS=live_fragments or {"BACKEND": "tests.backends.InterleavingBackend"}
        )
        self.live.enable()
        backend = get_backend()
        assert all(hasattr(backend, name) for name in ("armed", "published", "subscriptions")), type(backend)
        self.backend = cast("Interleaving", backend)
        self.loop = asyncio.new_event_loop()
        self.pages: list[Page] = []
        # Every topic whose transaction committed, in order: what the backend must have received.
        self.committed: list[str] = []
        # The page whose stream is connecting: a step that lands inside the connect owes it too.
        self.connecting: Page | None = None

    def teardown(self) -> None:
        for page in self.connected():
            assert page.stream is not None
            self.run(page.stream.close())
        # What still runs on the loop, a bus listener among them, ends before the loop closes.
        if tasks := asyncio.all_tasks(self.loop):
            for task in tasks:
                task.cancel()
            self.run(asyncio.wait(tasks))
        self.loop.run_until_complete(self.loop.shutdown_asyncgens())
        self.loop.close()
        self.live.disable()
        for clock in self.clocks:
            clock.stop()

    def now(self) -> int:
        return self.clock

    def run[T](self, step: Coroutine[Any, Any, T]) -> T:
        return self.loop.run_until_complete(step)

    def connected(self) -> list[Page]:
        return [page for page in self.pages if page.stream is not None]

    def dropped(self) -> list[Page]:
        return [page for page in self.pages if page.stream is None]

    async def open_stream(self, page: Page, url: str, last_id: str | None = None) -> Stream:
        headers = {} if last_id is None else {"Last-Event-ID": last_id}
        self.connecting = page
        try:
            response = await AsyncClient().get(url, headers=headers)
        finally:
            self.connecting = None
        assert response.status_code == HTTPStatus.OK, response.status_code
        stream = Stream(StreamReader(response), page.frames)
        # The first frame comes after a thread hop; every later one only after the loop's turns.
        async with asyncio.timeout(TIMEOUT):
            await stream.opened.wait()
        return stream

    async def handover(self, page: Page, refs: list[str]) -> None:
        """The client's handover: open the new stream from the old one's last id, then close the old one."""
        old = page.stream
        assert old is not None
        assert old.last_id is not None
        url = stream_url(refs, old.last_id)
        # The new refs from the start: a step that lands inside the connect owes them.
        page.refs = refs
        page.stream = await self.open_stream(page, url)
        await old.close()
        page.url = url

    def draw_page(self, data: st.DataObject, pages: list[Page]) -> Page:
        return pages[data.draw(st.integers(0, len(pages) - 1), label="page")]

    def owe(self, topic: str) -> None:
        # A dropped page is owed it too: its reconnect catches up.
        for page in self.pages:
            page.owe(page.subscribed(topic))

    def restart(self) -> None:
        self.restart_backend()
        for page in self.pages:
            if page.stream is not None or page is self.connecting:
                page.owe(page.subscribed())

    def restart_backend(self) -> None:
        """`MemoryBackend` has no listener: every open subscription gets the `REFRESH_ALL` a reconnect sends."""
        assert isinstance(self.backend, InterleavingBackend)
        restart_listener(self.backend)

    def publish_elsewhere(self, topic: str) -> None:
        """Another request's committed publish, landing inside a connect.

        It goes to the backend directly: `refresh()` can't open a transaction inside the event loop.
        """
        self.backend.publish(topic)
        self.committed.append(topic)
        self.owe(topic)

    # ---- the steps ----

    @precondition(lambda self: len(self.pages) < MAX_PAGES)
    @rule(refs=st.lists(st.sampled_from(REFS), min_size=1, max_size=4, unique=True))
    def connect(self, refs: list[str]) -> None:
        """A new page opens its stream, from the time it was rendered."""
        page = Page(refs=refs, url=stream_url(refs, str(self.clock)))
        self.pages.append(page)
        page.stream = self.run(self.open_stream(page, page.url))

    @rule(topic=st.sampled_from(TOPICS), in_atomic=st.booleans())
    def publish_committed(self, topic: str, *, in_atomic: bool) -> None:
        if in_atomic:
            with transaction.atomic():
                refresh(topic)
        else:
            refresh(topic)
        self.committed.append(topic)
        self.owe(topic)

    @rule(topic=st.sampled_from(TOPICS), in_savepoint=st.booleans())
    def publish_rolled_back(self, topic: str, *, in_savepoint: bool) -> None:
        """A publish whose transaction, or whose savepoint in a committed one, rolls back."""
        if in_savepoint:
            with transaction.atomic(), contextlib.suppress(RolledBackError):
                fail_after_publishing(topic)
        else:
            with contextlib.suppress(RolledBackError):
                fail_after_publishing(topic)
        self.run(self.quiet())
        for page in self.connected():
            assert not page.frames, f"a rolled-back publish to {topic!r} reached {page.refs}: {page.frames}"

    @precondition(lambda self: bool(self.connected()))
    @rule(data=st.data())
    def rotate(self, data: st.DataObject) -> None:
        """The handover a `rotate` frame starts: the same refs on a new stream."""
        page = self.draw_page(data, self.connected())
        self.run(self.handover(page, page.refs))

    @precondition(lambda self: any(len(page.refs) < len(REFS) for page in self.connected()))
    @rule(data=st.data())
    def inject_fragment(self, data: st.DataObject) -> None:
        page = self.draw_page(data, [page for page in self.connected() if len(page.refs) < len(REFS)])
        ref = data.draw(st.sampled_from([ref for ref in REFS if ref not in page.refs]), label="ref")
        self.run(self.handover(page, [*page.refs, ref]))

    @precondition(lambda self: any(len(page.refs) > 1 for page in self.connected()))
    @rule(data=st.data())
    def remove_fragment(self, data: st.DataObject) -> None:
        """A fragment leaves the page; the last one never does, since a page without fragments has no stream."""
        page = self.draw_page(data, [page for page in self.connected() if len(page.refs) > 1])
        ref = data.draw(st.sampled_from(page.refs), label="ref")
        self.run(self.handover(page, [kept for kept in page.refs if kept != ref]))

    @precondition(lambda self: bool(self.connected()))
    @rule(data=st.data())
    def drop_connection(self, data: st.DataObject) -> None:
        self.run(self.drop(self.draw_page(data, self.connected())))

    async def drop(self, page: Page) -> None:
        """Its stream ends, as when the network goes; nothing if it has none by then."""
        if (old := page.stream) is None:
            return
        page.last_id = old.last_id
        page.stream = None
        await old.close()

    @precondition(lambda self: bool(self.dropped()))
    @rule(data=st.data(), offline=st.sampled_from((0, *PAUSES)), retry_ms=st.integers(*stream.RETRY_MS))
    def reconnect(self, data: st.DataObject, offline: float, retry_ms: int) -> None:
        """EventSource's retry, `retry:` after the network is back: the URL it was opened with, and the last id it read.

        A retry longer than CATCH_UP_MARGIN, which most are, is what makes catch-up count from
        `since`; a page offline past LAST_PUBLISHED_TTL can't be caught up.
        """
        page = self.draw_page(data, self.dropped())
        self.clock += int(offline * 1000) + retry_ms
        page.stream = self.run(self.open_stream(page, page.url, page.last_id))

    @precondition(lambda self: bool(self.connected()))
    @rule()
    def restart_listener(self) -> None:
        """The listener loses its connection and reconnects (`restart_backend`)."""
        self.restart()

    @rule(step=st.sampled_from(CONNECT_STEPS), topic=st.sampled_from((*TOPICS, None)))
    def arm_next_connect(self, step: str, topic: str | None) -> None:
        """The next connect to reach `step` meets a publish to `topic` right after it, or a restart for `None`."""
        self.backend.armed[step] = self.restart if topic is None else lambda: self.publish_elsewhere(topic)

    @rule(seconds=st.sampled_from(PAUSES))
    def time_passes(self, seconds: float) -> None:
        self.clock += int(seconds * 1000)

    # ---- after every step ----

    @invariant()
    def no_rolled_back_publish_reached_the_backend(self) -> None:
        assert self.backend.published == self.committed

    @invariant()
    def every_subscribed_ref_is_refreshed(self) -> None:
        """Each connected page's owed refs refreshed, then the loop drained and the slate cleared."""
        self.run(self.quiet())
        for page in self.connected():
            missed = page.missed()
            assert not missed, f"{sorted(missed)} were never refreshed on the page of {page.refs}: {page.frames}"
            page.owed.clear()
            page.frames.clear()

    async def settle(self) -> None:
        """Return once every publish so far is in the subscriptions' queues: at once with `MemoryBackend`."""

    async def quiet(self) -> None:
        """Turn the loop until no subscription holds an item and no frame has arrived for `QUIET_TURNS` turns."""
        await self.settle()
        calm = 0
        while calm < QUIET_TURNS:
            frames = sum(len(page.frames) for page in self.pages)
            await asyncio.sleep(0)
            busy = any(
                not subscription.queue.empty()
                for subscription in self.backend.subscriptions
                if not self.backend.closed(subscription)
            )
            calm = 0 if busy or sum(len(page.frames) for page in self.pages) != frames else calm + 1


@pytest.mark.spec(RANDOMISED)
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("fragments")
# A failing run shrinks for about 20 s, and Hypothesis takes pytest-timeout's exception
# for one more failure to shrink: the limit leaves the shrink room to finish.
@pytest.mark.timeout(120)
def test_the_stream_converges_under_any_interleaving() -> None:
    run_state_machine_as_test(StreamMachine, settings=SETTINGS)
