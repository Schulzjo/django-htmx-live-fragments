"""The planned rotation: `event: rotate` after `STREAM_MAX_AGE`, randomised, then the stream's end.

See docs/spec/stream.md#stream-lifecycle ("planned rotation"), docs/spec/wire-format.md
and docs/spec/security.md#trust-model (the revocation bound). Ages are in seconds of the
event loop's clock; ids in milliseconds. The fragments touch no database.
"""

from __future__ import annotations

import asyncio
import json
import random
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.test import AsyncClient
from django.test import override_settings

from django_live_fragments import LiveFragment
from django_live_fragments import stream
from django_live_fragments.backends import get_backend
from tests.backends import ClockBackend
from tests.backends import TrackingBackend
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from tests.sse import Frame

LIFECYCLE = "stream.md#stream-lifecycle"
FRAMES = "wire-format.md#frames"
TIME = "wire-format.md#time"
TRUST = "security.md#trust-model"

URL = "/_live/stream/"
# A topic no ref name contains.
TOPIC = "topic-rot-4b9e"
# How late a frame that is due may arrive on a loaded runner.
SLACK = 0.15
# The least spread of 8 rotations drawn from ±20% of 1 s; below it in about 1 run in 250,000.
LEAST_SPREAD = 0.05
# A connect's confirmed time, and the backend's later one.
AT_CONNECT = 1_000
LATER = 2_000


class FragmentCodeError(Exception):
    """What a fragment's own code raises in these tests."""


def _raise(*_: object) -> bool:
    msg = "the fragment's code failed"
    raise FragmentCodeError(msg)


def define(name: str, allowed: Callable[[Any], bool] = lambda _: True) -> None:
    attributes = {
        "name": name,
        "template": "unused.html",
        "allowed": allowed,
        "refresh_on": lambda _: [TOPIC],
    }
    type(name.replace(".", "_"), (LiveFragment,), attributes)


@pytest.fixture(autouse=True)
def fragments(registry: None) -> None:
    define("rot.a")
    define("rot.raises", allowed=_raise)


def live(backend: str = "TrackingBackend", *, age: float = 0.3, heartbeat: float = 0.1) -> Any:
    return override_settings(
        LIVE_FRAGMENTS={
            "BACKEND": f"tests.backends.{backend}",
            "HEARTBEAT_SECONDS": heartbeat,
            "STREAM_MAX_AGE": age,
        }
    )


@pytest.fixture
def memory() -> Iterator[TrackingBackend]:
    with live():
        built = get_backend()
        assert type(built) is TrackingBackend
        yield built


@pytest.fixture
def clock() -> Iterator[ClockBackend]:
    """A backend with no gap whose confirmed time the test sets: `AT_CONNECT` to start with."""
    with live("ClockBackend"):
        built = get_backend()
        assert isinstance(built, ClockBackend)
        built.clock = AT_CONNECT
        yield built


def loop_time() -> float:
    return asyncio.get_running_loop().time()


async def open_stream(query: str) -> StreamReader:
    response = await AsyncClient().get(f"{URL}?{query}")
    assert response.status_code == HTTPStatus.OK, response.status_code
    return StreamReader(response)


async def next_of(reader: StreamReader, event: str, within: float = 3.0) -> Frame:
    """The next frame of `event`, past any others."""
    async with asyncio.timeout(within):
        while (frame := await reader.frame(within=within)).event != event:
            pass
    return frame


async def until_the_end(reader: StreamReader, within: float) -> list[Frame]:
    """Every frame until the stream ends, each due `within` seconds."""
    frames = []
    while True:
        try:
            frames.append(await reader.frame(within=within))
        except EOFError:
            return frames


def since() -> str:
    return f"since={now_ms()}"


# ---- when it rotates ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.spec(TRUST)
@pytest.mark.asyncio
async def test_a_stream_rotates_within_the_spread_of_stream_max_age() -> None:
    age = 1.0

    async def rotation() -> tuple[float, float]:
        """Seconds from the connect to `rotate`, and from the first frame to `rotate`."""
        start = loop_time()
        reader = await open_stream(f"f=rot.a&{since()}")
        try:
            await reader.frame()
            first = loop_time()
            await next_of(reader, "rotate")
            rotated = loop_time()
        finally:
            await reader.close()
        return rotated - start, rotated - first

    with live(age=age, heartbeat=0.3):
        measured = await asyncio.gather(*(rotation() for _ in range(8)))

    from_connect = [took for took, _ in measured]
    assert all(0.8 * age <= took <= 1.2 * age + SLACK for took in from_connect), from_connect
    # Drawn per stream: the first frames come within milliseconds of each subscription.
    from_first_frame = [took for _, took in measured]
    assert max(from_first_frame) - min(from_first_frame) > LEAST_SPREAD, from_first_frame


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.spec(TRUST)
@pytest.mark.parametrize(("pick", "factor"), [pytest.param(min, 0.8, id="-20%"), pytest.param(max, 1.2, id="+20%")])
@pytest.mark.asyncio
async def test_rotation_reaches_each_bound(
    monkeypatch: pytest.MonkeyPatch, pick: Callable[..., float], factor: float
) -> None:
    # A random draw can't show a bound off by a little; a draw that always lands on it can.
    monkeypatch.setattr(random, "uniform", pick)
    age = 2.0
    with live(age=age, heartbeat=0.5):
        start = loop_time()
        reader = await open_stream(f"f=rot.a&{since()}")
    try:
        await next_of(reader, "rotate")
        took = loop_time() - start
    finally:
        await reader.close()

    # Neither a spread of ±10% nor a rotation noticed only at the next heartbeat lands here.
    assert factor * age <= took < factor * age + 0.2, took


# ---- the frame ----


@pytest.mark.spec(FRAMES)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_the_rotate_frame(clock: ClockBackend) -> None:
    reader = await open_stream(f"f=rot.a&{since()}")
    try:
        await reader.frame()
        clock.clock = LATER
        rotate = await next_of(reader, "rotate")
    finally:
        await reader.close()

    # An id to resume from, and a data line, without which SSE dispatches nothing.
    assert rotate.raw == f"id: {LATER}\nevent: rotate\ndata:".encode()


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_the_rotate_id_holds_while_a_ref_raised(clock: ClockBackend) -> None:
    reader = await open_stream(f"f=rot.raises&f=rot.a&{since()}")
    try:
        await reader.frame()
        clock.clock = LATER
        rotate = await next_of(reader, "rotate")
    finally:
        await reader.close()

    assert rotate.id == str(AT_CONNECT)


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_the_rotate_id_holds_while_a_topic_waits_in_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(random, "uniform", min)
    with live("ClockBackend", age=0.5, heartbeat=0.2):
        clock = get_backend()
        assert isinstance(clock, ClockBackend)
        clock.clock = AT_CONNECT
        reader = await open_stream(f"f=rot.a&{since()}")
    try:
        await reader.frame()
        assert (await reader.frame()).event == "heartbeat"
        # The body waits at its yield, past the rotation's time, while a topic reaches its queue.
        await asyncio.sleep(0.5)
        clock.publish(TOPIC)
        # MemoryBackend delivers through call_soon_threadsafe, a turn of the loop later.
        await asyncio.sleep(0.01)
        assert not clock.subscriptions[0].queue.empty()
        clock.clock = LATER
        rotate = await reader.frame()
        delivered = await reader.frame()
    finally:
        await reader.close()

    assert rotate.event == "rotate", rotate.raw
    assert rotate.id == str(AT_CONNECT), rotate.raw
    assert delivered.event == "refresh", delivered.raw


# ---- after it ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.spec(TRUST)
@pytest.mark.asyncio
async def test_after_rotate_the_stream_delivers_and_heartbeats_then_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    # A heartbeat longer than the slack: an end noticed only at the next heartbeat is late.
    grace = 1.2
    monkeypatch.setattr(stream, "ROTATE_GRACE", grace)
    monkeypatch.setattr(random, "uniform", min)
    with live(age=1.1, heartbeat=0.5):
        memory = get_backend()
        assert isinstance(memory, TrackingBackend)
        reader = await open_stream(f"f=rot.a&{since()}")
    (subscription,) = memory.subscriptions
    try:
        await next_of(reader, "rotate")
        rotated = loop_time()
        memory.publish(TOPIC)
        after = await until_the_end(reader, within=2 * grace)
        ended = loop_time()
    finally:
        await reader.close()

    events = [frame.event for frame in after]
    assert "refresh" in events, events
    assert [json.loads(frame.data or "") for frame in after if frame.event == "refresh"] == [["rot.a"]]
    # Heartbeats every 0.5 s go on through the grace.
    assert events.count("heartbeat") >= 2, events  # noqa: PLR2004
    assert set(events) == {"refresh", "heartbeat"}, events
    assert grace <= ended - rotated < grace + SLACK, ended - rotated
    assert memory.closed(subscription)


@pytest.mark.spec(LIFECYCLE)
def test_the_grace_after_rotate_is_ten_seconds() -> None:
    assert stream.ROTATE_GRACE == 10  # noqa: PLR2004


# ---- faults ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_planned_rotation_during_a_publish_burst_sends_no_refresh_all(memory: TrackingBackend) -> None:
    # The age the `memory` fixture sets: another override would build another backend.
    age = 0.3
    burst = asyncio.Event()

    async def publish_burst() -> None:
        while not burst.is_set():
            memory.publish(TOPIC)
            await asyncio.sleep(0.005)

    start = loop_time()
    old = await open_stream(f"f=rot.a&{since()}")
    publisher = asyncio.ensure_future(publish_burst())
    new = None
    try:
        # A queue that never empties for long must not keep the rotation waiting.
        frames = [await old.frame()]
        async with asyncio.timeout(1.2 * age + SLACK):
            while frames[-1].event != "rotate":
                frames.append(await old.frame())
        rotated = loop_time() - start
        frames += [await old.frame() for _ in range(20)]
        burst.set()
        await publisher
        # The handover: the new stream opens from the old one's last id before the old one closes.
        last_id = frames[-1].id
        assert last_id is not None
        new = await open_stream(f"f=rot.a&since={last_id}")
        handover = [await new.frame(), await new.frame()]
    finally:
        burst.set()
        await publisher
        await old.close()
        if new is not None:
            await new.close()

    assert 0.8 * age <= rotated, rotated
    events = [frame.event for frame in frames]
    assert "refresh-all" not in events, events
    assert events.count("rotate") == 1, events
    assert events.count("refresh") >= 10, events  # noqa: PLR2004
    assert [frame.event for frame in handover] == ["heartbeat", "refresh"]
    assert json.loads(handover[1].data or "") == ["rot.a"]
