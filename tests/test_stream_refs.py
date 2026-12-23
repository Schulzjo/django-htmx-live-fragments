"""The refs a stream doesn't subscribe: skipped and raising refs, the warning, the held id.

See docs/spec/stream.md#the-stream-view, docs/spec/wire-format.md#frames,
docs/spec/wire-format.md#time and docs/spec/security.md. The synthetic fragments touch no
database; the rooms of the test project, looked up the recommended way, do.
"""

from __future__ import annotations

import json
import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import quote

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.template import TemplateSyntaxError
from django.template import engines
from django.test import AsyncClient
from django.test import RequestFactory
from django.test import override_settings

from django_live_fragments import LiveFragment
from django_live_fragments.backends import get_backend
from django_live_fragments.backends.base import REFRESH_ALL
from django_live_fragments.fragments import registry as fragment_registry
from tests.backends import ClockBackend
from tests.backends import TrackingBackend
from tests.project.testapp.fragments import RoomByUuidFragment
from tests.project.testapp.fragments import RoomFragment
from tests.project.testapp.models import Room
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from tests.sse import Frame

VIEW = "stream.md#the-stream-view"
FRAMES = "wire-format.md#frames"
TIME = "wire-format.md#time"
REFS_AND_KEYS = "wire-format.md#refs-and-keys"
TRUST_MODEL = "security.md#trust-model"
ATTACKS = "security.md#attacks-and-expected-results"
LOGGING = "settings.md#logging"

URL = "/_live/stream/"
LOGGER = "django_live_fragments"

# Topics no ref name contains.
TOPIC_X = "topic-x-0b7e"
TOPIC_Y = "topic-y-e2c9"
# One character, which a bare string returned by refresh_on() would subscribe.
TOPIC_CHAR = "q"
ROOM_TOPIC = "topic-room-31f6"

# A connect's confirmed time, and the backend's later one.
AT_CONNECT = 1_000
LATER = 2_000


class FragmentCodeError(Exception):
    """What a fragment's own code raises in these tests."""


def _raise(*_: object) -> Any:
    msg = "the fragment's code failed"
    raise FragmentCodeError(msg)


def _raise_lookup(_: str) -> object:
    msg = "not a key_type exception of a malformed key"
    raise LookupError(msg)


def define(
    name: str,
    topics: object = (TOPIC_X, TOPIC_Y),
    *,
    allowed: Callable[[Any], bool] = lambda _: True,
    refresh_on: Callable[[Any], object] | None = None,
    key_type: Callable[[str], object] | None = None,
) -> None:
    """Register a fragment named `name`, whose `refresh_on()` returns `topics` unless given. It is
    keyed, so that a ref without a key is malformed, only if `key_type` is given."""
    attributes: dict[str, object] = {
        "name": name,
        "template": "unused.html",
        "allowed": allowed,
        "refresh_on": refresh_on or (lambda _: topics),
    }
    if key_type is not None:
        attributes["key_type"] = staticmethod(key_type)
    type(name.replace(".", "_"), (LiveFragment,), attributes)


@pytest.fixture(autouse=True)
def fragments(registry: None) -> None:
    # The watcher shares every topic another ref could subscribe, so it is in every frame.
    define("refs.watcher", [TOPIC_X, TOPIC_Y, TOPIC_CHAR, ROOM_TOPIC])
    define("refs.alpha", [TOPIC_X])
    define("refs.int", key_type=int)
    define("refs.denied", allowed=lambda _: False)
    define("refs.allowed_raises", allowed=_raise)
    define("refs.refresh_on_raises", refresh_on=_raise)
    define("refs.key_type_raises", key_type=_raise_lookup)


def live(backend: str = "TrackingBackend") -> Any:
    return override_settings(LIVE_FRAGMENTS={"BACKEND": f"tests.backends.{backend}", "HEARTBEAT_SECONDS": 0.05})


@pytest.fixture(autouse=True)
def backend() -> Iterator[TrackingBackend]:
    with live():
        built = get_backend()
        assert isinstance(built, TrackingBackend)
        yield built


@pytest.fixture
def clock() -> Iterator[ClockBackend]:
    """A backend with no gap whose confirmed time the test sets: `AT_CONNECT` to start with."""
    with live("ClockBackend"):
        built = get_backend()
        assert isinstance(built, ClockBackend)
        built.clock = AT_CONNECT
        yield built


async def open_stream(query: str, client: AsyncClient | None = None) -> StreamReader:
    response = await (client or AsyncClient()).get(f"{URL}?{query}")
    assert response.status_code == HTTPStatus.OK, response.status_code
    return StreamReader(response)


async def read(query: str, count: int = 3, client: AsyncClient | None = None) -> list[Frame]:
    """The first `count` frames of a stream, which is then left."""
    reader = await open_stream(query, client)
    try:
        return [await reader.frame() for _ in range(count)]
    finally:
        await reader.close()


async def next_of(reader: StreamReader, event: str) -> Frame:
    """The next frame of `event`, past any heartbeats."""
    for _ in range(50):
        frame = await reader.frame()
        if frame.event == event:
            return frame
        assert frame.event == "heartbeat", frame.raw
    msg = f"no {event} frame"
    raise AssertionError(msg)


def refs_of(frame: Frame) -> list[str]:
    assert frame.data is not None
    refs = json.loads(frame.data)
    assert isinstance(refs, list)
    return sorted(refs)


def warning_of(frame: Frame) -> dict[str, Any]:
    assert frame.event == "warning", frame.raw
    assert frame.data is not None
    warning = json.loads(frame.data)
    assert isinstance(warning, dict)
    return warning


def errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def since() -> str:
    return f"since={now_ms()}"


# ---- the request ----


@pytest.mark.asyncio
@pytest.mark.spec(VIEW)
async def test_the_fragments_of_one_connect_share_its_request() -> None:
    """A lookup one fragment keeps on the request is there for the next, and not for the
    fragments of another connect."""
    seen: list[Any] = []

    def record(self: LiveFragment) -> bool:
        seen.append(self.request)
        return True

    define("refs.first", allowed=record)
    define("refs.second", allowed=record)

    await read(f"f=refs.first:1&f=refs.second&f=refs.first:2&{since()}", count=1)
    await read(f"f=refs.first:1&{since()}", count=1)

    first, *others, next_connect = seen
    assert len(others) == 2  # noqa: PLR2004
    assert all(request is first for request in others)
    assert next_connect is not first


# ---- skipped refs ----


SKIPPED = [
    pytest.param("refs.unknown", id="unknown name"),
    pytest.param("Refs.Alpha", id="name not in the name format"),
    # Keyed or not: an empty key is malformed, not missing.
    pytest.param("refs.int:", id="empty key"),
    pytest.param("refs.alpha:", id="empty key of an unkeyed fragment"),
    pytest.param("refs.int", id="missing key"),
    pytest.param("refs.int:1:2", id="key with a colon"),
    pytest.param("refs.int:abc", id="key key_type rejects"),
    pytest.param("refs.int:007", id="key that doesn't round-trip"),
    pytest.param("refs.int:" + "1" * 65, id="key over 64 characters"),
    pytest.param("refs.denied", id="allowed false"),
]


@pytest.mark.spec(VIEW)
@pytest.mark.parametrize("skipped", SKIPPED)
@pytest.mark.asyncio
async def test_a_skipped_ref_is_named_in_the_catch_up_frame_and_the_warning(
    skipped: str, backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    reader = await open_stream(f"f={skipped}&f=refs.watcher&{since()}")
    try:
        frames = [await reader.frame() for _ in range(3)]
        backend.publish(TOPIC_X)
        backend.publish(TOPIC_Y)
        live = [await next_of(reader, "refresh"), await next_of(reader, "refresh")]
    finally:
        await reader.close()

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh"]
    assert warning_of(frames[1]) == {"skipped_refs": [skipped]}
    assert refs_of(frames[2]) == [skipped]
    assert [refs_of(frame) for frame in live] == [["refs.watcher"], ["refs.watcher"]]
    assert errors(caplog) == []


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_skipped_ref_is_covered_by_refresh_all() -> None:
    # Without `since`, catch-up is impossible.
    frames = await read("f=refs.denied&f=refs.watcher")

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh-all"]
    assert warning_of(frames[1]) == {"skipped_refs": ["refs.denied"]}
    assert frames[2].data == ""


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_connect_whose_refs_are_all_skipped_is_an_ordinary_stream() -> None:
    frames = await read(f"f=refs.denied&f=refs.unknown&{since()}", count=5)

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh", "heartbeat", "heartbeat"]
    assert warning_of(frames[1]) == {"skipped_refs": ["refs.denied", "refs.unknown"]}
    assert refs_of(frames[2]) == ["refs.denied", "refs.unknown"]


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_ref_skipped_twice_is_named_once() -> None:
    frames = await read(f"f=refs.denied&f=refs.denied&{since()}")

    assert warning_of(frames[1]) == {"skipped_refs": ["refs.denied"]}
    assert frames[2].data is not None
    assert json.loads(frames[2].data) == ["refs.denied"]


# A ref is echoed back in two frames; a line break in it must not start a line of its own.
CRAFTED = [
    pytest.param("refs.int:1\n\nevent: refresh-all\nid: 9", id="LF"),
    pytest.param("refs.int:1\r\rretry: 1\rdata: x", id="CR"),
    pytest.param("refs.unknown\r\n\r\nevent: rotate", id="CRLF"),
]


@pytest.mark.spec(ATTACKS)
@pytest.mark.parametrize("crafted", CRAFTED)
@pytest.mark.asyncio
async def test_a_crafted_ref_adds_no_frame_and_no_field(crafted: str) -> None:
    frames = await read(f"f={quote(crafted, safe='')}&f=refs.watcher&{since()}", count=5)

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh", "heartbeat", "heartbeat"]
    # EventSource also ends a line at a lone CR, which the parser here doesn't.
    assert all(b"\r" not in frame.raw for frame in frames)
    assert {name: len(values) for name, values in frames[1].fields.items()} == {"event": 1, "data": 1}
    assert {name: len(values) for name, values in frames[2].fields.items()} == {"id": 1, "event": 1, "data": 1}
    assert warning_of(frames[1]) == {"skipped_refs": [crafted]}
    assert refs_of(frames[2]) == [crafted]


# ---- raising refs ----


RAISING = [
    pytest.param("refs.allowed_raises", FragmentCodeError, id="allowed raises"),
    pytest.param("refs.refresh_on_raises", FragmentCodeError, id="refresh_on raises"),
    pytest.param("refs.key_type_raises:1", LookupError, id="key_type raises another exception"),
]


@pytest.mark.spec(VIEW)
@pytest.mark.spec(LOGGING)
@pytest.mark.parametrize(("raising", "exception"), RAISING)
@pytest.mark.asyncio
async def test_a_raising_ref_is_logged_named_and_reported(
    raising: str, exception: type[Exception], backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    # The raising ref comes first: the refs after it are subscribed as usual.
    with caplog.at_level(logging.ERROR, LOGGER):
        reader = await open_stream(f"f={raising}&f=refs.watcher&{since()}")
    try:
        frames = [await reader.frame() for _ in range(3)]
        backend.publish(TOPIC_X)
        live = await next_of(reader, "refresh")
    finally:
        await reader.close()

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh"]
    assert warning_of(frames[1]) == {"failed_refs": [raising]}
    assert refs_of(frames[2]) == [raising]
    assert refs_of(live) == ["refs.watcher"]
    (line,) = errors(caplog)
    assert line.name == LOGGER
    assert line.levelno == logging.ERROR
    assert line.exc_info is not None
    assert line.exc_info[0] is exception
    assert repr(raising) in line.getMessage()


def _strings() -> Iterator[str]:
    yield TOPIC_X


@pytest.mark.spec(VIEW)
@pytest.mark.spec(LOGGING)
@pytest.mark.parametrize(
    ("returned", "named"),
    [
        pytest.param(lambda: TOPIC_CHAR, ["str"], id="a bare string"),
        pytest.param(lambda: {TOPIC_X}, ["set"], id="a set"),
        pytest.param(lambda: None, ["NoneType"], id="None"),
        pytest.param(lambda: [TOPIC_X, 7], ["list", "int"], id="a list with an int"),
        pytest.param(lambda: (TOPIC_X, b"y"), ["tuple", "bytes"], id="a tuple with bytes"),
        pytest.param(_strings, ["generator"], id="a generator"),
    ],
)
@pytest.mark.asyncio
async def test_refresh_on_returning_anything_but_a_list_or_tuple_of_strings_is_a_raising_ref(
    returned: Callable[[], object], named: list[str], backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    define("refs.bad_topics", refresh_on=lambda _: returned())
    with caplog.at_level(logging.ERROR, LOGGER):
        reader = await open_stream(f"f=refs.bad_topics&f=refs.watcher&{since()}")
    try:
        frames = [await reader.frame() for _ in range(3)]
        # Each topic the returned value holds, and a bare string's character.
        backend.publish(TOPIC_X)
        backend.publish(TOPIC_CHAR)
        live = [await next_of(reader, "refresh"), await next_of(reader, "refresh")]
    finally:
        await reader.close()

    assert warning_of(frames[1]) == {"failed_refs": ["refs.bad_topics"]}
    assert refs_of(frames[2]) == ["refs.bad_topics"]
    assert [refs_of(frame) for frame in live] == [["refs.watcher"], ["refs.watcher"]]
    (line,) = errors(caplog)
    assert line.name == LOGGER
    message = line.getMessage()
    assert "refs.bad_topics" in message
    for type_name in named:
        assert re.search(rf"\b{type_name}\b", message), message


@pytest.mark.spec(VIEW)
@pytest.mark.parametrize("topics", [pytest.param([TOPIC_X], id="list"), pytest.param((TOPIC_X,), id="tuple")])
@pytest.mark.asyncio
async def test_refresh_on_returning_a_list_or_tuple_of_strings_is_subscribed(
    topics: object, backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    define("refs.good_topics", topics)
    reader = await open_stream(f"f=refs.good_topics&{since()}")
    try:
        first = await reader.frame()
        backend.publish(TOPIC_X)
        refresh = await next_of(reader, "refresh")
    finally:
        await reader.close()

    assert first.event == "heartbeat"
    assert refs_of(refresh) == ["refs.good_topics"]
    assert errors(caplog) == []


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_raising_ref_is_covered_by_refresh_all(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, LOGGER):
        frames = await read("f=refs.allowed_raises&f=refs.watcher&since=abc")

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh-all"]
    assert warning_of(frames[1]) == {"failed_refs": ["refs.allowed_raises"]}
    assert len(errors(caplog)) == 1


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_the_catch_up_frame_names_published_skipped_and_failed_refs_each_once(
    backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    # Published after `since`, before the connect: caught up.
    start = since()
    backend.publish(TOPIC_X)
    with caplog.at_level(logging.ERROR, LOGGER):
        frames = await read(f"f=refs.alpha&f=refs.denied&f=refs.allowed_raises&f=refs.denied&f=refs.alpha&{start}")

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh"]
    assert warning_of(frames[1]) == {"failed_refs": ["refs.allowed_raises"], "skipped_refs": ["refs.denied"]}
    assert frames[2].data is not None
    named = json.loads(frames[2].data)
    assert sorted(named) == ["refs.allowed_raises", "refs.alpha", "refs.denied"]
    assert len(named) == len(set(named))


# ---- the warning ----


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_the_warning_is_sent_once_before_the_catch_up_frame_without_an_id(
    backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, LOGGER):
        reader = await open_stream(f"f=refs.denied&f=refs.allowed_raises&f=refs.watcher&{since()}")
    try:
        frames = [await reader.frame() for _ in range(3)]
        backend.publish(TOPIC_X)
        frames.append(await next_of(reader, "refresh"))
        frames += [await reader.frame(), await reader.frame()]
    finally:
        await reader.close()

    assert [frame.event for frame in frames[:3]] == ["heartbeat", "warning", "refresh"]
    assert [frame.event for frame in frames].count("warning") == 1
    warning = frames[1]
    # An id here would claim publishes the catch-up frame after it hasn't delivered yet.
    assert set(warning.fields) == {"event", "data"}, warning.raw
    assert warning.data is not None
    assert json.loads(warning.data) == {"failed_refs": ["refs.allowed_raises"], "skipped_refs": ["refs.denied"]}


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_no_warning_when_nothing_is_skipped_or_failed(backend: TrackingBackend) -> None:
    quiet = await read(f"f=refs.alpha&{since()}", count=2)
    start = since()
    backend.publish(TOPIC_X)
    caught_up = await read(f"f=refs.alpha&{start}", count=2)

    assert [frame.event for frame in caught_up] == ["heartbeat", "refresh"]
    assert [frame.event for frame in quiet] == ["heartbeat", "heartbeat"]


# ---- the held id ----


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_the_stream_holds_its_id_while_a_ref_raised(clock: ClockBackend) -> None:
    first_since = now_ms()
    reader = await open_stream(f"f=refs.allowed_raises&f=refs.watcher&since={first_since}")
    # The subscription is live and took AT_CONNECT; the body hasn't started.
    clock.clock = LATER
    try:
        frames = [await reader.frame() for _ in range(3)]
        clock.publish(TOPIC_X)
        frames.append(await next_of(reader, "refresh"))
        frames.append(await next_of(reader, "heartbeat"))
    finally:
        await reader.close()

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh", "refresh", "heartbeat"]
    assert frames[0].id == str(first_since)
    assert [frame.id for frame in frames[2:]] == [str(AT_CONNECT)] * 3


@pytest.mark.spec(TIME)
@pytest.mark.parametrize("path", ["catch-up", "early", "live"])
@pytest.mark.parametrize(
    ("refs", "expected"),
    [
        pytest.param("f=refs.allowed_raises&f=refs.watcher", AT_CONNECT, id="held"),
        pytest.param("f=refs.watcher", LATER, id="not held"),
    ],
)
@pytest.mark.asyncio
async def test_a_refresh_all_carries_the_held_id_or_the_confirmed_time(
    clock: ClockBackend, path: str, refs: str, expected: int
) -> None:
    # A refresh-all comes from a missing `since`, from the queue before the catch-up, or later.
    reader = await open_stream(refs + ("" if path == "catch-up" else f"&{since()}"))
    clock.clock = LATER
    (subscription,) = clock.subscriptions
    if path == "early":
        subscription.queue.put_nowait(REFRESH_ALL)
    try:
        frames = [await reader.frame()]
        frames.append(await reader.frame())
        if frames[-1].event == "warning":
            frames.append(await reader.frame())
        if path == "live":
            # Past the catch-up: the body waits on its queue.
            subscription.queue.put_nowait(REFRESH_ALL)
            frames.append(await next_of(reader, "refresh-all"))
    finally:
        await reader.close()

    assert frames[-1].event == "refresh-all"
    assert frames[-1].id == str(expected)


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_a_skipped_ref_doesnt_hold_the_id(clock: ClockBackend) -> None:
    reader = await open_stream(f"f=refs.denied&f=refs.watcher&{since()}")
    clock.clock = LATER
    try:
        frames = [await reader.frame() for _ in range(3)]
        clock.publish(TOPIC_X)
        frames.append(await next_of(reader, "refresh"))
    finally:
        await reader.close()

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh", "refresh"]
    assert [frame.id for frame in frames[2:]] == [str(LATER)] * 2


# ---- the attack table: rooms only members see ----


def _make_rooms() -> dict[str, Any]:
    alice = User.objects.create_user("alice")
    bob = User.objects.create_user("bob")
    alices = Room.objects.create(name="alice's room")
    alices.members.add(alice)
    bobs = Room.objects.create(name="bob's room")
    bobs.members.add(bob)
    return {"alice": alice, "alices": alices, "bobs": bobs}


@pytest.fixture
def rooms() -> dict[str, Any]:
    return _make_rooms()


@pytest.fixture
def as_alice(rooms: dict[str, Any]) -> AsyncClient:
    client = AsyncClient()
    client.force_login(rooms["alice"])
    return client


@pytest.fixture
def room_with_topic() -> None:
    """`sec.room`: the test project's room fragment, refreshed by `ROOM_TOPIC`."""
    type("SecRoom", (RoomFragment,), {"name": "sec.room", "refresh_on": lambda _: [ROOM_TOPIC]})


@pytest.mark.spec(TRUST_MODEL)
@pytest.mark.spec(ATTACKS)
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("room_with_topic")
@pytest.mark.asyncio
async def test_a_forged_ref_to_another_users_key_is_not_subscribed(
    rooms: dict[str, Any], as_alice: AsyncClient, backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    forged = f"sec.room:{rooms['bobs'].pk}"
    own = f"sec.room:{rooms['alices'].pk}"
    reader = await open_stream(f"f={forged}&f={own}&f=refs.watcher&{since()}", as_alice)
    try:
        frames = [await reader.frame() for _ in range(3)]
        backend.publish(ROOM_TOPIC)
        live = await next_of(reader, "refresh")
        frames += [live, await reader.frame(), await reader.frame()]
    finally:
        await reader.close()
    fetched = await as_alice.get(f"/_live/f/sec.room/{rooms['bobs'].pk}/")

    assert warning_of(frames[1]) == {"skipped_refs": [forged]}
    assert refs_of(frames[2]) == [forged]
    assert refs_of(live) == sorted([own, "refs.watcher"])
    assert all(forged.encode() not in frame.raw for frame in frames[3:])
    assert fetched.status_code == HTTPStatus.FORBIDDEN
    assert errors(caplog) == []


@pytest.mark.spec(TRUST_MODEL)
@pytest.mark.spec(ATTACKS)
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("room_with_topic")
@pytest.mark.asyncio
async def test_an_anonymous_connect_for_a_non_public_fragment_is_not_subscribed(
    rooms: dict[str, Any], backend: TrackingBackend
) -> None:
    ref = f"sec.room:{rooms['alices'].pk}"
    reader = await open_stream(f"f={ref}&f=refs.watcher&{since()}")
    try:
        frames = [await reader.frame() for _ in range(3)]
        backend.publish(ROOM_TOPIC)
        live = await next_of(reader, "refresh")
    finally:
        await reader.close()
    fetched = await AsyncClient().get(f"/_live/f/sec.room/{rooms['alices'].pk}/")

    assert warning_of(frames[1]) == {"skipped_refs": [ref]}
    assert refs_of(frames[2]) == [ref]
    assert refs_of(live) == ["refs.watcher"]
    assert fetched.status_code == HTTPStatus.FORBIDDEN


# ---- the required tests, on the test project's own rooms ----


@pytest.fixture
def project_fragments() -> None:
    """The test project's rooms, in the registry the synthetic fragments live in."""
    for cls in (RoomFragment, RoomByUuidFragment):
        fragment_registry[cls.name] = cls


def key_of(room: Room, by: str) -> str:
    return str(room.pk) if by == "pk" else str(room.uuid)


@pytest.mark.spec(ATTACKS)
@pytest.mark.required("keyed IDOR")
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("project_fragments")
@pytest.mark.parametrize(("name", "by"), [("testapp.room", "pk"), ("testapp.room_by_uuid", "uuid")])
@pytest.mark.asyncio
async def test_keyed_idor(
    rooms: dict[str, Any], as_alice: AsyncClient, caplog: pytest.LogCaptureFixture, name: str, by: str
) -> None:
    # Alice is in a room of her own, so a lookup that ignores the key would find it.
    bobs = f"{name}:{key_of(rooms['bobs'], by)}"
    alices = f"{name}:{key_of(rooms['alices'], by)}"
    another_users_key = await as_alice.get(f"/_live/f/{name}/{key_of(rooms['bobs'], by)}/")
    own = await as_alice.get(f"/_live/f/{name}/{key_of(rooms['alices'], by)}/")
    frames = await read(f"f={bobs}&f={alices}&{since()}", client=as_alice)

    assert another_users_key.status_code == HTTPStatus.FORBIDDEN
    assert own.status_code == HTTPStatus.OK
    assert warning_of(frames[1]) == {"skipped_refs": [bobs]}
    assert refs_of(frames[2]) == [bobs]
    assert errors(caplog) == []


def _room_7_and_1000(alice: User) -> Room:
    for pk in (7, 1000):
        room = Room.objects.create(pk=pk, name=f"room {pk}")
        room.members.add(alice)
    return Room.objects.get(pk=7)


def _render_tag(name: str, key: str | None, user: User) -> str:
    request = RequestFactory().get("/")
    request.user = user
    tag = "{% live_fragment name %}" if key is None else "{% live_fragment name key=key %}"
    template = engines["django"].from_string("{% load live_fragments %}" + tag)
    return template.render({"name": name, "key": key}, request)


@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.required("key type")
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("project_fragments")
@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("testapp.room", "abc"),
        ("testapp.room", "007"),
        ("testapp.room", "1_000"),
        ("testapp.room_by_uuid", "UPPER"),
    ],
)
@pytest.mark.asyncio
async def test_key_type(
    rooms: dict[str, Any], as_alice: AsyncClient, caplog: pytest.LogCaptureFixture, name: str, key: str
) -> None:
    # Past the key check, abc makes the lookup raise, and the others find room 7 or 1000.
    room_7 = await sync_to_async(_room_7_and_1000)(rooms["alice"])
    if key == "UPPER":
        key = str(room_7.uuid).upper()
    ref = f"{name}:{key}"

    fetched = await as_alice.get(f"/_live/f/{name}/{key}/")
    frames = await read(f"f={ref}&{since()}", client=as_alice)
    with pytest.raises(TemplateSyntaxError, match=re.escape(key)):
        await sync_to_async(_render_tag)(name, key, rooms["alice"])

    assert fetched.status_code == HTTPStatus.NOT_FOUND
    assert fetched.headers.get("LF-Response") == "1"
    assert warning_of(frames[1]) == {"skipped_refs": [ref]}
    assert refs_of(frames[2]) == [ref]
    assert errors(caplog) == []


@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.required("key type")
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("project_fragments")
@pytest.mark.parametrize("name", ["testapp.room", "testapp.room_by_uuid"])
@pytest.mark.asyncio
async def test_key_type_without_a_key(
    rooms: dict[str, Any], as_alice: AsyncClient, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    fetched = await as_alice.get(f"/_live/f/{name}/")
    frames = await read(f"f={name}&{since()}", client=as_alice)
    with pytest.raises(TemplateSyntaxError, match=re.escape(repr(name))):
        await sync_to_async(_render_tag)(name, None, rooms["alice"])

    assert fetched.status_code == HTTPStatus.NOT_FOUND
    assert fetched.headers.get("LF-Response") == "1"
    assert warning_of(frames[1]) == {"skipped_refs": [name]}
    assert refs_of(frames[2]) == [name]
    assert errors(caplog) == []


@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.spec(ATTACKS)
@pytest.mark.asyncio
async def test_a_missing_key_is_skipped_before_any_fragment_code(caplog: pytest.LogCaptureFixture) -> None:
    # Each of these raises once it runs, which would name the ref in `failed_refs` and log an ERROR.
    define("refs.keyed_raises", allowed=_raise, key_type=str)
    refs = ["refs.keyed_raises", "refs.key_type_raises"]
    frames = await read("&".join(f"f={ref}" for ref in refs) + f"&{since()}")

    assert warning_of(frames[1]) == {"skipped_refs": refs}
    assert errors(caplog) == []


@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("project_fragments")
@pytest.mark.asyncio
async def test_well_formed_keys_of_the_same_rooms_are_subscribed(rooms: dict[str, Any], as_alice: AsyncClient) -> None:
    # So each key of `test_key_type` is skipped for its form, not for the room it would find.
    room_7 = await sync_to_async(_room_7_and_1000)(rooms["alice"])
    refs = ["testapp.room:7", "testapp.room:1000", f"testapp.room_by_uuid:{room_7.uuid}"]
    frames = await read("&".join(f"f={ref}" for ref in refs) + f"&{since()}", 2, as_alice)

    assert [frame.event for frame in frames] == ["heartbeat", "heartbeat"]
