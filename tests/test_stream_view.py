"""The stream view and the frames it sends, against `MemoryBackend`.

See docs/spec/stream.md#the-stream-view and docs/spec/wire-format.md#frames. The fragments
here touch no database, so the tests need none.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import AsyncClient
from django.test import Client
from django.test import override_settings

from django_live_fragments import LiveFragment
from django_live_fragments import stream
from django_live_fragments.backends import get_backend
from django_live_fragments.backends.base import CLOSED
from tests.backends import BusError
from tests.backends import TrackingBackend
from tests.sse import AsgiConnection
from tests.sse import StreamReader
from tests.sse import now_ms
from tests.sse import parse_frame

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from tests.sse import Frame


VIEW = "stream.md#the-stream-view"
FRAMES = "wire-format.md#frames"

URL = "/_live/stream/"
FIRST_FRAME = re.compile(rb"retry: (?P<retry>[0-9]+)\nid: (?P<id>[0-9]+)\nevent: heartbeat\ndata:\n\n")

# The bounds of `retry`, as the spec states them.
RETRY_LEAST = 1_000
RETRY_MOST = 10_000

# Topics no ref name contains, so finding one on the wire means a topic reached it.
TOPIC_X = "topic-x-9f3c"
TOPIC_Y = "topic-y-41aa"

# What the probe fragment saw: (method, key, whether a loop was running, the sync call it ran in).
probed: list[tuple[str, str | None, bool, int | None]] = []
# The sync_to_async call running now, numbered from 1, while `count_sync_calls` wraps them.
sync_calls: list[int] = []
active_call: list[int] = []


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _probe(method: str, key: str | None) -> None:
    probed.append((method, key, _loop_running(), active_call[-1] if active_call else None))


def _record_key_type(key: str) -> str:
    _probe("key_type", key)
    return key


class Probe(LiveFragment):
    """Records each call the stream makes into it; defined by the `fragments` fixture."""

    template = "unused.html"
    key_type: ClassVar[Callable[[str], object]] = staticmethod(_record_key_type)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        _probe("__init__", self.key)

    def allowed(self) -> bool:
        _probe("allowed", self.key)
        return True

    def refresh_on(self) -> list[str]:
        _probe("refresh_on", self.key)
        return [TOPIC_X]


def define(name: str, topics: list[str], *, allowed: bool = True, key_type: type = str) -> None:
    """Register a fragment named `name`, refreshed by `topics`, which `allowed()` answers alike for all."""

    def allowed_(self: LiveFragment) -> bool:
        return allowed

    def refresh_on(self: LiveFragment) -> list[str]:
        return topics

    attributes = {
        "name": name,
        "template": "unused.html",
        "key_type": key_type,
        "allowed": allowed_,
        "refresh_on": refresh_on,
    }
    type(name.replace(".", "_"), (LiveFragment,), attributes)


@pytest.fixture(autouse=True)
def fragments(registry: None) -> Iterator[None]:
    define("stream.alpha", [TOPIC_X])
    define("stream.beta", [TOPIC_X, TOPIC_Y], key_type=int)
    define("stream.gamma", [TOPIC_Y])
    define("stream.watcher", [TOPIC_X, TOPIC_Y])
    define("stream.denied", [TOPIC_X, TOPIC_Y], allowed=False)
    type("StreamProbe", (Probe,), {"name": "stream.probe"})
    probed.clear()
    yield
    probed.clear()


def live(**given: object) -> Any:
    """`override_settings` with these keys in `LIVE_FRAGMENTS`, and the tracking backend."""
    return override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.TrackingBackend", **given})


@pytest.fixture(autouse=True)
def backend() -> Iterator[TrackingBackend]:
    with live():
        built = get_backend()
        assert isinstance(built, TrackingBackend)
        yield built


async def connect(query: str, **headers: str) -> StreamReader:
    response = await AsyncClient().get(f"{URL}?{query}", headers=headers)
    assert response.status_code == HTTPStatus.OK, response.status_code
    return StreamReader(response)


async def read_to_the_end(reader: StreamReader, most: int = 5) -> None:
    """Read frames until the stream ends; `AssertionError` if `most` frames come first."""
    for _ in range(most):
        await reader.frame(within=1)
    msg = f"the stream sent {most} frames and didn't end"
    raise AssertionError(msg)


async def next_live_frame(reader: StreamReader) -> asyncio.Future[Frame]:
    """The next frame, read once the body is past its catch-up and waits on the queue.

    A topic published before that joins the catch-up frame instead of a live one.
    """
    pending = asyncio.ensure_future(reader.frame())
    await asyncio.sleep(0.05)
    return pending


def refs_of(data: str | None) -> list[str]:
    assert data is not None
    refs = json.loads(data)
    assert isinstance(refs, list)
    return sorted(refs)


# ---- the view ----


@pytest.mark.spec(VIEW)
@pytest.mark.required("WSGI")
def test_wsgi_raises_naming_the_requirement() -> None:
    # Django's sync test client goes through its WSGI handler.
    with pytest.raises(ImproperlyConfigured, match=r"^The stream view needs an ASGI server"):
        Client().get(f"{URL}?f=stream.alpha&since={now_ms()}")


@pytest.mark.spec(VIEW)
@pytest.mark.required("gzip")
@pytest.mark.asyncio
async def test_gzip_leaves_the_stream_alone() -> None:
    connection = AsgiConnection(f"{URL}?f=stream.alpha&since={now_ms()}", headers=[(b"accept-encoding", b"gzip")])
    with override_settings(MIDDLEWARE=["django.middleware.gzip.GZipMiddleware", *settings.MIDDLEWARE]):
        connection.start()
    try:
        start = await connection.message("http.response.start")
        first = await connection.message("http.response.body", 0)
        get_backend().publish(TOPIC_X)
        refresh = await connection.message("http.response.body", 1)
    finally:
        await connection.disconnect()

    assert (b"content-encoding", b"identity") in [(k.lower(), v) for k, v in start["headers"]]
    assert FIRST_FRAME.fullmatch(first["body"]), first["body"]
    frame = parse_frame(refresh["body"].removesuffix(b"\n\n"))
    assert refresh["body"].endswith(b"\n\n")
    assert frame.event == "refresh"
    assert refs_of(frame.data) == ["stream.alpha"]


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_no_f_answers_400() -> None:
    response = await AsyncClient().get(f"{URL}?since={now_ms()}")

    assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_an_empty_ref_is_a_stream_not_a_400() -> None:
    reader = await connect(f"f=&since={now_ms()}")
    try:
        first = await reader.frame()
    finally:
        await reader.close()

    assert first.event == "heartbeat"


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_response_headers() -> None:
    reader = await connect(f"f=stream.alpha&since={now_ms()}")
    await reader.close()
    headers = reader.response.headers

    assert headers["Content-Type"] == "text/event-stream"
    assert headers["Cache-Control"] == "no-cache"
    assert headers["X-Accel-Buffering"] == "no"
    assert headers["Content-Encoding"] == "identity"


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_subscribed_before_the_first_byte(backend: TrackingBackend) -> None:
    reader = await connect(f"f=stream.alpha&since={now_ms()}")
    # The response is in hand and no byte of its body has been read.
    subscribed = list(backend.subscriptions)
    backend.publish(TOPIC_X)
    try:
        await reader.frame()
        refresh = await reader.frame()
    finally:
        await reader.close()

    assert len(subscribed) == 1
    assert refresh.event == "refresh"
    assert refs_of(refresh.data) == ["stream.alpha"]


@pytest.fixture
def count_sync_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    real = sync_to_async

    def counting(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        number = len(sync_calls) + 1
        sync_calls.append(number)

        def numbered(*inner_args: Any, **inner_kwargs: Any) -> Any:
            active_call.append(number)
            try:
                return func(*inner_args, **inner_kwargs)
            finally:
                active_call.pop()

        return real(numbered, *args, **kwargs)

    sync_calls.clear()
    monkeypatch.setattr(stream, "sync_to_async", counting)
    return sync_calls


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_refs_are_resolved_in_one_sync_call_off_the_loop(count_sync_calls: list[int]) -> None:
    reader = await connect(f"f=stream.probe&f=stream.probe:k1&since={now_ms()}")
    # Counted before the body starts, whose first step is a sync call of its own.
    before_the_body = list(count_sync_calls)
    await reader.close()

    assert before_the_body == [1]
    assert sorted(((method, key) for method, key, _, _ in probed), key=lambda seen: (seen[0], seen[1] or "")) == [
        ("__init__", None),
        ("__init__", "k1"),
        ("allowed", None),
        ("allowed", "k1"),
        ("key_type", "k1"),
        ("refresh_on", None),
        ("refresh_on", "k1"),
    ]
    assert all(not loop and call == 1 for _, _, loop, call in probed), probed


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_fragments_are_built_with_the_connects_request(backend: TrackingBackend) -> None:
    # allowed() reads request.user, which is why the refs are resolved in a sync call.
    def allowed(self: LiveFragment) -> bool:
        return bool(self.request.user.is_anonymous)

    attributes = {
        "name": "stream.anonymous",
        "template": "unused.html",
        "allowed": allowed,
        "refresh_on": lambda _: [TOPIC_X],
    }
    type("StreamAnonymous", (LiveFragment,), attributes)
    reader = await connect(f"f=stream.anonymous&f=stream.anonymous:k&since={now_ms()}")
    backend.publish(TOPIC_X)
    try:
        await reader.frame()
        refresh = await reader.frame()
    finally:
        await reader.close()

    assert refs_of(refresh.data) == ["stream.anonymous", "stream.anonymous:k"]


@pytest.mark.spec(VIEW)
@pytest.mark.parametrize(
    "skipped",
    [
        pytest.param("stream.unknown", id="unknown name"),
        pytest.param("Stream.Alpha", id="name not in the name format"),
        pytest.param("stream.alpha:", id="empty key"),
        pytest.param("stream.beta:1:2", id="key with a colon"),
        pytest.param("stream.beta:abc", id="key key_type rejects"),
        pytest.param("stream.beta:007", id="key that doesn't round-trip"),
        pytest.param("stream.beta:" + "1" * 65, id="key over 64 characters"),
        pytest.param("stream.denied", id="allowed false"),
    ],
)
@pytest.mark.asyncio
async def test_skipped_refs_are_not_subscribed(skipped: str, backend: TrackingBackend) -> None:
    # The watcher shares every topic the skipped ref would subscribe.
    reader = await connect(f"f={skipped}&f=stream.watcher&since={now_ms()}")
    try:
        await reader.frame()
        pending = await next_live_frame(reader)
        backend.publish(TOPIC_X)
        frames = [await pending]
        backend.publish(TOPIC_Y)
        frames.append(await reader.frame())
    finally:
        await reader.close()

    assert [refs_of(frame.data) for frame in frames] == [["stream.watcher"], ["stream.watcher"]]


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_ref_without_a_key_builds_with_key_none() -> None:
    reader = await connect(f"f=stream.probe&since={now_ms()}")
    await reader.close()

    assert ("__init__", None) in [(method, key) for method, key, _, _ in probed]
    assert "key_type" not in [method for method, _, _, _ in probed]


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_key_reaches_a_fragment_that_takes_none(backend: TrackingBackend) -> None:
    reader = await connect(f"f=stream.alpha:k&since={now_ms()}")
    backend.publish(TOPIC_X)
    try:
        await reader.frame()
        refresh = await reader.frame()
    finally:
        await reader.close()

    assert refs_of(refresh.data) == ["stream.alpha:k"]


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_closed_ends_the_stream(backend: TrackingBackend) -> None:
    reader = await connect(f"f=stream.alpha&since={now_ms()}")
    await reader.frame()
    (subscription,) = backend.subscriptions
    subscription.queue.put_nowait(CLOSED)

    with pytest.raises(EOFError):
        await reader.frame()
    assert backend.closed(subscription)


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_closed_ends_a_stream_waiting_on_its_queue() -> None:
    with live(HEARTBEAT_SECONDS=0.05):
        backend = get_backend()
        assert isinstance(backend, TrackingBackend)
        reader = await connect(f"f=stream.alpha&since={now_ms()}")
    try:
        await reader.frame()
        # A heartbeat: the body is past its catch-up and waits on the queue.
        assert (await reader.frame(within=1)).event == "heartbeat"
        (subscription,) = backend.subscriptions
        subscription.queue.put_nowait(CLOSED)
        with pytest.raises(EOFError):
            await read_to_the_end(reader)
    finally:
        await reader.close()
    assert backend.closed(subscription)


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_the_subscription_is_closed_when_the_reader_leaves(backend: TrackingBackend) -> None:
    reader = await connect(f"f=stream.alpha&since={now_ms()}")
    await reader.frame()
    (subscription,) = backend.subscriptions
    open_before = not backend.closed(subscription)

    await reader.close()

    assert open_before
    assert backend.closed(subscription)


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_the_subscription_is_closed_on_disconnect_through_the_asgi_handler(backend: TrackingBackend) -> None:
    connection = AsgiConnection(f"{URL}?f=stream.alpha&since={now_ms()}")
    connection.start()
    await connection.message("http.response.body", 0)
    (subscription,) = backend.subscriptions
    open_before = not backend.closed(subscription)

    await connection.disconnect()

    assert open_before
    assert backend.closed(subscription)


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_the_subscription_is_closed_when_the_body_raises() -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.FailingClockBackend"}):
        backend = get_backend()
        assert isinstance(backend, TrackingBackend)
        reader = await connect(f"f=stream.alpha&since={now_ms()}")
        await reader.frame()
        (subscription,) = backend.subscriptions
        backend.publish(TOPIC_X)

        # The next frame needs the backend's confirmed time, which raises.
        with pytest.raises(BusError):
            await reader.frame()
    assert backend.closed(subscription)


# ---- the frames ----


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_first_frame() -> None:
    reader = await connect("f=stream.alpha&since=1761400000123")
    try:
        chunk = await reader.chunk()
    finally:
        await reader.close()

    match = FIRST_FRAME.fullmatch(chunk)
    assert match is not None, chunk
    assert match["id"] == b"1761400000123"


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_retry_is_randomised_within_bounds() -> None:
    retries = []
    for _ in range(200):
        reader = await connect(f"f=stream.alpha&since={now_ms()}")
        try:
            retries.append(int((await reader.frame()).retry or "-1"))
        finally:
            await reader.close()

    assert all(RETRY_LEAST <= retry <= RETRY_MOST for retry in retries), (min(retries), max(retries))
    assert len(set(retries)) > 1


@pytest.mark.spec(FRAMES)
@pytest.mark.parametrize(("pick", "expected"), [(min, str(RETRY_LEAST)), (max, str(RETRY_MOST))])
@pytest.mark.asyncio
async def test_retry_reaches_each_bound(
    monkeypatch: pytest.MonkeyPatch, pick: Callable[..., int], expected: str
) -> None:
    # A random draw can't show a bound off by one; a draw that always lands on it can.
    monkeypatch.setattr(random, "randint", pick)
    reader = await connect(f"f=stream.alpha&since={now_ms()}")
    try:
        first = await reader.frame()
    finally:
        await reader.close()

    assert first.retry == expected


@pytest.mark.spec(FRAMES)
@pytest.mark.spec(VIEW)
@pytest.mark.parametrize(
    ("query", "header", "first_id"),
    [
        pytest.param("since=123", None, "123", id="since"),
        pytest.param("since=7", None, "7", id="one digit"),
        pytest.param("since=" + "9" * 15, None, "9" * 15, id="15 digits"),
        pytest.param("since=123", "456", "456", id="Last-Event-ID over since"),
        pytest.param("", "456", "456", id="Last-Event-ID alone"),
        pytest.param("since=123", "abc", "0", id="malformed Last-Event-ID, no fall back"),
        pytest.param("since=123", "", "0", id="empty Last-Event-ID, no fall back"),
        pytest.param("", None, "0", id="missing"),
        pytest.param("since=", None, "0", id="empty"),
        pytest.param("since=abc", None, "0", id="letters"),
        pytest.param("since=%D9%A3", None, "0", id="non-ASCII digit"),
        pytest.param("since=" + "9" * 16, None, "0", id="16 digits"),
        pytest.param("since=%2B1", None, "0", id="plus sign"),
        pytest.param("since=-1", None, "0", id="negative"),
        pytest.param("since=%201", None, "0", id="leading space"),
        pytest.param("since=1.5", None, "0", id="decimal"),
    ],
)
@pytest.mark.asyncio
async def test_the_first_id_is_since(query: str, header: str | None, first_id: str) -> None:
    headers = {} if header is None else {"Last-Event-ID": header}
    reader = await connect(f"f=stream.alpha&{query}", **headers)
    try:
        first = await reader.frame()
    finally:
        await reader.close()

    assert first.id == first_id


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_a_heartbeat_every_heartbeat_seconds() -> None:
    with live(HEARTBEAT_SECONDS=0.05):
        # Built before `since` is taken, or its gap is later than the margin allows.
        get_backend()
        reader = await connect(f"f=stream.alpha&since={now_ms()}")
    try:
        await reader.frame()
        heartbeats = [await reader.frame(within=1), await reader.frame(within=1)]
    finally:
        await reader.close()

    for heartbeat in heartbeats:
        # Only the first frame sets `retry`.
        assert set(heartbeat.fields) == {"id", "event", "data"}, heartbeat.raw
        assert heartbeat.event == "heartbeat"
        assert heartbeat.id is not None
        assert heartbeat.id.isascii()
        assert heartbeat.id.isdigit()
        assert heartbeat.data == ""


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_publish_after_a_heartbeat_is_delivered() -> None:
    # A get abandoned when a heartbeat timed out must not swallow the next topic.
    with live(HEARTBEAT_SECONDS=0.3):
        backend = get_backend()
        reader = await connect(f"f=stream.alpha&since={now_ms()}")
    try:
        await reader.frame()
        heartbeat = await reader.frame(within=1)
        # The body is waiting again by now: publish into that wait, not into a paused body.
        asyncio.get_running_loop().call_later(0.1, backend.publish, TOPIC_X)
        refresh = await reader.frame(within=1)
    finally:
        await reader.close()

    assert heartbeat.event == "heartbeat"
    assert refresh.event == "refresh"
    assert refs_of(refresh.data) == ["stream.alpha"]


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_a_live_refresh_names_the_refs_of_each_topic(backend: TrackingBackend) -> None:
    reader = await connect(f"f=stream.alpha&f=stream.beta:1&f=stream.gamma&since={now_ms()}")
    try:
        first = await reader.frame()
        pending = await next_live_frame(reader)
        backend.publish(TOPIC_X)
        frames = [await pending]
        backend.publish(TOPIC_Y)
        frames.append(await reader.frame())
    finally:
        await reader.close()

    assert [frame.event for frame in frames] == ["refresh", "refresh"]
    assert all(set(frame.fields) == {"id", "event", "data"} for frame in frames), [f.raw for f in frames]
    assert refs_of(frames[0].data) == ["stream.alpha", "stream.beta:1"]
    assert refs_of(frames[1].data) == ["stream.beta:1", "stream.gamma"]
    for frame in frames:
        assert frame.id is not None
        assert frame.id.isdigit()
    wire = first.raw + b"".join(frame.raw for frame in frames)
    assert TOPIC_X.encode() not in wire
    assert TOPIC_Y.encode() not in wire


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_a_ref_sent_twice_is_named_once(backend: TrackingBackend) -> None:
    reader = await connect(f"f=stream.alpha&f=stream.alpha&since={now_ms()}")
    backend.publish(TOPIC_X)
    try:
        await reader.frame()
        refresh = await reader.frame()
    finally:
        await reader.close()

    assert refs_of(refresh.data) == ["stream.alpha"]


@pytest.mark.spec(FRAMES)
@pytest.mark.asyncio
async def test_every_event_has_a_data_line() -> None:
    with live(HEARTBEAT_SECONDS=0.05):
        backend = get_backend()
        reader = await connect(f"f=stream.alpha&since={now_ms()}")
    try:
        frames = [await reader.frame(), await reader.frame(within=1)]
        backend.publish(TOPIC_X)
        # More heartbeats may come first.
        for _ in range(50):
            if frames[-1].event == "refresh":
                break
            frames.append(await reader.frame())
    finally:
        await reader.close()

    assert {frame.event for frame in frames} == {"heartbeat", "refresh"}
    for frame in frames:
        assert re.search(rb"(?m)^data(:|$)", frame.raw), frame.raw
