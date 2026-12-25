"""The stream: the refs a connect may see, subscribed before its first byte, and its frames.

See docs/spec/stream.md#the-stream-view, docs/spec/stream.md#stream-lifecycle and
docs/spec/wire-format.md (frames, time). Times are in milliseconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import random
import re
import time
import weakref
from dataclasses import dataclass
from dataclasses import field
from http import HTTPStatus
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.db import connections
from django.http import HttpResponse
from django.http import StreamingHttpResponse

from django_live_fragments import conf
from django_live_fragments.backends import get_backend
from django_live_fragments.backends.base import CLOSED
from django_live_fragments.backends.base import REFRESH_ALL
from django_live_fragments.fragments import fragment_class
from django_live_fragments.fragments import is_allowed
from django_live_fragments.fragments import ref_is_well_formed

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from collections.abc import Iterable

    from django.http import HttpRequest

    from django_live_fragments.backends.base import Backend
    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.fragments import LiveFragment

logger = logging.getLogger("django_live_fragments")

SINCE_FORMAT = re.compile(r"[0-9]{1,15}")
# EventSource's reconnect delay, randomised so that a worker's streams don't all return at once.
RETRY_MS = (1_000, 10_000)
# STREAM_MAX_AGE's spread, so that streams opened together don't rotate together.
ROTATE_SPREAD = (0.8, 1.2)
# Seconds a stream stays open after `rotate` for a client that hasn't closed it.
ROTATE_GRACE = 10.0
# What `_Live.next_item` returns when the rotation or the end is due, before any heartbeat.
_DEADLINE = object()
# When this process last logged a refused connect, by `time.monotonic()`.
_refused_logged_at: float | None = None
# The closes scheduled for subscriptions whose body never started, kept until they finish.
_closing: set[asyncio.Task[None]] = set()


def _log_refused(error: Exception) -> None:
    # Every open tab retries during an outage, so one line per LIVENESS_INTERVAL.
    global _refused_logged_at  # noqa: PLW0603
    now = time.monotonic()
    if _refused_logged_at is not None and now - _refused_logged_at < conf.LIVENESS_INTERVAL:
        return
    _refused_logged_at = now
    logger.warning("A stream connect was answered 503: %s", type(error).__name__, exc_info=error)


def parse_since(value: str | None) -> int | None:
    """`since` as milliseconds, or `None` when it is missing or malformed."""
    if value is None or SINCE_FORMAT.fullmatch(value) is None:
        return None
    return int(value)


def parse_dropped(value: str | None) -> int:
    """The refs the client left out to fit the URL budget, in the format of `since`; 0 when malformed."""
    if value is None or SINCE_FORMAT.fullmatch(value) is None:
        return 0
    return int(value)


async def connect(
    request: HttpRequest, refs: list[str], since: int | None, left_out: int
) -> StreamingHttpResponse | HttpResponse:
    """The stream for `refs`, subscribed to their topics before it is returned; 503 if the bus fails it.

    `left_out` counts the refs the client left out of the URL (`dropped`); it is only logged.
    """
    # request.user loads the session lazily, which async code may not do.
    resolved = await sync_to_async(_resolve_refs)(request, refs)
    if resolved.dropped or left_out:
        # A silently partial subscription would leave a fragment that renders and never updates.
        logger.warning(
            "A stream connect had more refs than it subscribes: %d over MAX_REFS (%d), "
            "and %d the client left out to fit the URL budget.",
            resolved.dropped,
            conf.MAX_REFS,
            left_out,
        )
    settings = conf.live_settings()
    backend = get_backend()
    topics = list(resolved.refs_by_topic)
    subscription = None
    try:
        # Subscribed before the read: the publisher records a time before it publishes, so
        # every publish is read, delivered, or both.
        async with asyncio.timeout(conf.CONNECT_TIMEOUT):
            subscription = await backend.subscribe(topics)
            confirmed = backend.confirmed_time()
            published = await backend.last_published(topics)
            gap = await backend.last_gap()
    except BaseException as error:
        if subscription is not None:
            await subscription.close()
        if isinstance(error, Exception):
            # The bus is unreachable or stalled; the client reopens with its backoff.
            _log_refused(error)
            return HttpResponse(status=HTTPStatus.SERVICE_UNAVAILABLE)
        raise
    # Counted from the subscription, so that the revocation bound covers its whole life.
    rotate_at = asyncio.get_running_loop().time() + settings.STREAM_MAX_AGE * random.uniform(*ROTATE_SPREAD)  # noqa: S311
    catch_up = _catch_up(topics, since, published, gap)
    # Nothing awaits from here to the body's `try`, so nothing can end the connect between them.
    body = _frames(
        _Live(subscription, backend, resolved, settings.HEARTBEAT_SECONDS, confirmed, rotate_at), since, catch_up
    )
    response = StreamingHttpResponse(body, content_type="text/event-stream")
    # A client that leaves while middleware's response phase runs, or middleware that raises
    # there, makes Django drop the response without starting the body or closing it.
    dropped = weakref.finalize(response, _close_if_unstarted, body, subscription, asyncio.get_running_loop())
    dropped.atexit = False
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    # GZipMiddleware compresses a streaming response that names no encoding, and on Django
    # 6.0 without flushing, so no frame would leave the server.
    response["Content-Encoding"] = "identity"
    return response


def _catch_up(topics: list[str], since: int | None, published: dict[str, int], gap: int | None) -> list[str] | None:
    """The topics published since `since`, less the margin; `None` when catch-up is impossible."""
    if since is None:
        return None
    start = since - int(conf.CATCH_UP_MARGIN * 1000)
    # A time stamped in the margin expires LAST_PUBLISHED_TTL after its stamp, not after since.
    if start < _now_ms() - int(conf.LAST_PUBLISHED_TTL * 1000) or (gap is not None and gap > start):
        return None
    return [topic for topic in topics if topic in published and published[topic] > start]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _close_if_unstarted(
    body: AsyncGenerator[bytes], subscription: Subscription, loop: asyncio.AbstractEventLoop
) -> None:
    """Close the subscription of a response dropped before its body started; a started body closes its own."""
    if inspect.getasyncgenstate(body) != inspect.AGEN_CREATED:
        return

    def close() -> None:
        task = loop.create_task(subscription.close())
        _closing.add(task)
        task.add_done_callback(_closing.discard)

    # The last reference may go in a middleware's thread; a closed loop has nothing left to close.
    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(close)


@dataclass
class _Resolved:
    """What a connect's refs come to: each topic and its refs, and the refs left unsubscribed."""

    refs_by_topic: dict[str, list[str]] = field(default_factory=dict)
    # An unknown name, a malformed key or allowed() false: outside what the stream's ids claim.
    skipped: list[str] = field(default_factory=list)
    # The fragment's code raised, or refresh_on() returned no list or tuple of strings.
    failed: list[str] = field(default_factory=list)
    # The distinct refs over MAX_REFS, never built.
    dropped: int = 0


def _resolve_refs(request: HttpRequest, refs: list[str]) -> _Resolved:
    """The refs the request may see by topic, in the order sent, and those skipped or failed.

    Closes the database connections it opened: an open stream holds none.
    """
    try:
        return _resolve(request, refs)
    finally:
        _close_connections()


def _close_connections() -> None:
    # A connection inside a transaction holds the caller's: a TestCase's, or one around the
    # test client (stream.md#the-stream-view). The view runs in none of its own.
    for connection in connections.all(initialized_only=True):
        if not connection.in_atomic_block:
            connection.close()


def _resolve(request: HttpRequest, refs: list[str]) -> _Resolved:
    resolved = _Resolved()
    distinct = list(dict.fromkeys(refs))
    # Before any ref is built: the cap bounds the work a connect does.
    resolved.dropped = max(0, len(distinct) - conf.MAX_REFS)
    for ref in distinct[: conf.MAX_REFS]:
        try:
            fragment = _build(request, ref)
            # A skipped ref is subscribed to nothing, so a forged list can only shrink the subscription.
            if fragment is None or not is_allowed(fragment):
                resolved.skipped.append(ref)
                continue
            topics = fragment.refresh_on()
        except Exception:
            # Maybe a passing database error: the client fetches the ref, then retries it.
            logger.exception("Live fragment ref %r raised at connect, and is not subscribed.", ref)
            resolved.failed.append(ref)
            continue
        # A bare string would subscribe its characters.
        if not isinstance(topics, list | tuple) or not all(isinstance(topic, str) for topic in topics):
            logger.error(
                "%s.refresh_on() returned %s, not a list or tuple of strings: ref %r is not subscribed.",
                fragment.name,
                _type_of(topics),
                ref,
            )
            resolved.failed.append(ref)
            continue
        for topic in topics:
            named = resolved.refs_by_topic.setdefault(topic, [])
            if ref not in named:
                named.append(ref)
    return resolved


def _type_of(value: object) -> str:
    """The type of `value`, and of the items that make a list or tuple wrong."""
    name = type(value).__name__
    if not isinstance(value, list | tuple):
        return name
    wrong = dict.fromkeys(type(item).__name__ for item in value if not isinstance(item, str))
    return f"{name} of {', '.join(wrong)}"


def _build(request: HttpRequest, ref: str) -> LiveFragment | None:
    """The fragment `ref` names, or `None` for an unknown name or a malformed or missing key."""
    name, colon, after_colon = ref.partition(":")
    # `name:` has an empty key, which is malformed for every fragment, not missing.
    key = after_colon if colon else None
    cls = fragment_class(name)
    if cls is None or not ref_is_well_formed(cls, key):
        return None
    return cls(request, key)


@dataclass
class _Live:
    """One stream's subscription, and what its frames are built from."""

    subscription: Subscription
    backend: Backend
    resolved: _Resolved
    heartbeat: float
    # The backend's confirmed time, taken when the subscription went live.
    confirmed: int
    # The event loop's times of the planned rotation, and of the end once `rotate` is sent.
    rotate_at: float
    end_at: float | None = None

    @property
    def refs_by_topic(self) -> dict[str, list[str]]:
        return self.resolved.refs_by_topic

    def confirm(self) -> int:
        """The id of the next frame: a new confirmed time only while no topic waits in the queue.

        While a ref is unsubscribed because it raised, the id holds at the connect's.
        """
        if self.subscription.queue.empty() and not self.resolved.failed:
            self.confirmed = self.backend.confirmed_time()
        return self.confirmed

    def warning_frame(self) -> bytes | None:
        """`event: warning` naming the refs left unsubscribed, or `None` when there are none.

        It has no id: it comes before the catch-up frame, so an id could claim what that hasn't delivered.
        """
        warning: dict[str, object] = {
            "dropped_refs": self.resolved.dropped,
            "failed_refs": self.resolved.failed,
            "skipped_refs": self.resolved.skipped,
        }
        reported = {key: value for key, value in warning.items() if value}
        return _frame("warning", None, json.dumps(reported)) if reported else None

    def catch_up_frame(self, catch_up: list[str] | None, early: list[str | object]) -> bytes | None:
        """`refresh-all`, the catch-up `refresh` frame, or `None` when it would name no ref.

        `early` is what the queue held: it joins the catch-up, or `refresh-all` covers it.
        """
        if catch_up is None or REFRESH_ALL in early:
            return _frame("refresh-all", self.confirm())
        # The skipped and failed refs too, so the client fetches each through the refresh view.
        published = _refs_of(self.refs_by_topic, [*catch_up, *early])
        refs = list(dict.fromkeys([*published, *self.resolved.skipped, *self.resolved.failed]))
        return _frame("refresh", self.confirm(), json.dumps(refs)) if refs else None

    def rotate_frame(self, now: float) -> bytes | None:
        """`event: rotate` once its time has come, the first time only; it starts the grace."""
        if self.end_at is not None or now < self.rotate_at:
            return None
        self.end_at = now + ROTATE_GRACE
        return _frame("rotate", self.confirm())

    def until_deadline(self, now: float) -> float:
        """Seconds until the rotation, or until the end once `rotate` is sent."""
        return (self.rotate_at if self.end_at is None else self.end_at) - now

    async def next_item(self, until_deadline: float) -> str | object | None:
        """The next queue item; `None` when a heartbeat is due, `_DEADLINE` when the rotation or the end is."""
        try:
            return await asyncio.wait_for(self.subscription.queue.get(), min(self.heartbeat, until_deadline))
        except TimeoutError:
            return _DEADLINE if until_deadline < self.heartbeat else None

    def live_frame(self, item: str | object | None) -> bytes | None:
        """The frame for a queue item, or a heartbeat for `None`; no frame for a topic naming no ref."""
        id_ = self.confirm()
        if item is None:
            return _frame("heartbeat", id_)
        if item is REFRESH_ALL:
            return _frame("refresh-all", id_)
        refs = _refs_of(self.refs_by_topic, [item])
        return _frame("refresh", id_, json.dumps(refs)) if refs else None


async def _frames(live: _Live, since: int | None, catch_up: list[str] | None) -> AsyncGenerator[bytes]:
    queue = live.subscription.queue
    try:
        # Middleware's response phase ran since the view closed its connections, and may have
        # opened one (a session save), which Django would keep until the stream ends.
        await sync_to_async(_close_connections)()
        # A spread of reconnects, not a secret.
        retry = random.randint(*RETRY_MS)  # noqa: S311
        yield _frame("heartbeat", 0 if since is None else since, retry=retry)
        early = []
        while not queue.empty():
            early.append(queue.get_nowait())
        if CLOSED in early:
            return
        # Before the catch-up frame, so the client knows which refs are unsubscribed before it fetches them.
        if (warning := live.warning_frame()) is not None:
            yield warning
        if (frame := live.catch_up_frame(catch_up, early)) is not None:
            yield frame
        loop = asyncio.get_running_loop()
        while True:
            now = loop.time()
            # Checked on every turn, so that a queue that never empties can't delay it.
            if (rotate := live.rotate_frame(now)) is not None:
                yield rotate
            if (until_deadline := live.until_deadline(now)) <= 0:
                return
            item = await live.next_item(until_deadline)
            if item is CLOSED:
                return
            if item is not _DEADLINE and (frame := live.live_frame(item)) is not None:
                yield frame
    finally:
        await live.subscription.close()


def _refs_of(refs_by_topic: dict[str, list[str]], topics: Iterable[object]) -> list[str]:
    """The refs of `topics`, each once, in the order the topics name them."""
    return list(
        dict.fromkeys(ref for topic in topics if isinstance(topic, str) for ref in refs_by_topic.get(topic, ()))
    )


def _frame(event: str, id_: int | None, data: str = "", retry: int | None = None) -> bytes:
    # SSE dispatches no event without a data line, so every frame has one, empty or not.
    lines = [] if retry is None else [f"retry: {retry}"]
    lines += [] if id_ is None else [f"id: {id_}"]
    lines += [f"event: {event}", f"data: {data}" if data else "data:"]
    return ("\n".join(lines) + "\n\n").encode()
