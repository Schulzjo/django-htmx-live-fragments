"""The stream: the refs a connect may see, subscribed before its first byte, and its frames.

See docs/spec/stream.md#the-stream-view, docs/spec/stream.md#stream-lifecycle and
docs/spec/wire-format.md (frames, time). Times are in milliseconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import random
import re
import time
import weakref
from dataclasses import dataclass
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
from django_live_fragments.fragments import key_is_well_formed

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from collections.abc import Iterable

    from django.http import HttpRequest

    from django_live_fragments.backends.base import Backend
    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.fragments import LiveFragment

SINCE_FORMAT = re.compile(r"[0-9]{1,15}")
# EventSource's reconnect delay, randomised so that a worker's streams don't all return at once.
RETRY_MS = (1_000, 10_000)
# The closes scheduled for subscriptions whose body never started, kept until they finish.
_closing: set[asyncio.Task[None]] = set()


def parse_since(value: str | None) -> int | None:
    """`since` as milliseconds, or `None` when it is missing or malformed."""
    if value is None or SINCE_FORMAT.fullmatch(value) is None:
        return None
    return int(value)


async def connect(request: HttpRequest, refs: list[str], since: int | None) -> StreamingHttpResponse | HttpResponse:
    """The stream for `refs`, subscribed to their topics before it is returned; 503 if the bus fails it."""
    # request.user loads the session lazily, which async code may not do.
    refs_by_topic = await sync_to_async(_refs_by_topic)(request, refs)
    heartbeat = conf.live_settings().HEARTBEAT_SECONDS
    backend = get_backend()
    topics = list(refs_by_topic)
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
            return HttpResponse(status=HTTPStatus.SERVICE_UNAVAILABLE)
        raise
    catch_up = _catch_up(topics, since, published, gap)
    # Nothing awaits from here to the body's `try`, so nothing can end the connect between them.
    body = _frames(_Live(subscription, backend, refs_by_topic, heartbeat, confirmed), since, catch_up)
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


def _refs_by_topic(request: HttpRequest, refs: list[str]) -> dict[str, list[str]]:
    """Each topic of the refs the request may see, and those refs, in the order sent.

    Closes the database connections it opened: an open stream holds none.
    """
    try:
        return _resolve(request, refs)
    finally:
        connections.close_all()


def _resolve(request: HttpRequest, refs: list[str]) -> dict[str, list[str]]:
    refs_by_topic: dict[str, list[str]] = {}
    for ref in dict.fromkeys(refs):
        fragment = _build(request, ref)
        # A skipped ref is subscribed to nothing, so a forged list can only shrink the subscription.
        if fragment is None or not fragment.allowed():
            continue
        for topic in fragment.refresh_on():
            named = refs_by_topic.setdefault(topic, [])
            if ref not in named:
                named.append(ref)
    return refs_by_topic


def _build(request: HttpRequest, ref: str) -> LiveFragment | None:
    """The fragment `ref` names, or `None` for an unknown name or a malformed key."""
    name, colon, key = ref.partition(":")
    cls = fragment_class(name)
    if cls is None:
        return None
    if not colon:
        return cls(request)
    # `name:` has an empty key, which is malformed, not missing.
    if not key_is_well_formed(cls, key):
        return None
    return cls(request, key)


@dataclass
class _Live:
    """One stream's subscription, and what its frames are built from."""

    subscription: Subscription
    backend: Backend
    refs_by_topic: dict[str, list[str]]
    heartbeat: float
    # The backend's confirmed time, taken when the subscription went live.
    confirmed: int

    def confirm(self) -> int:
        """The id of the next frame: a new confirmed time only while no topic waits in the queue."""
        if self.subscription.queue.empty():
            self.confirmed = self.backend.confirmed_time()
        return self.confirmed

    def catch_up_frame(self, catch_up: list[str] | None, early: list[str | object]) -> bytes | None:
        """`refresh-all`, the catch-up `refresh` frame, or `None` when it would name no ref.

        `early` is what the queue held: it joins the catch-up, or `refresh-all` covers it.
        """
        if catch_up is None or REFRESH_ALL in early:
            return _frame("refresh-all", self.confirm())
        refs = _refs_of(self.refs_by_topic, [*catch_up, *early])
        return _frame("refresh", self.confirm(), json.dumps(refs)) if refs else None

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
        await sync_to_async(connections.close_all)()
        # A spread of reconnects, not a secret.
        retry = random.randint(*RETRY_MS)  # noqa: S311
        yield _frame("heartbeat", 0 if since is None else since, retry=retry)
        early = []
        while not queue.empty():
            early.append(queue.get_nowait())
        if CLOSED in early:
            return
        if (frame := live.catch_up_frame(catch_up, early)) is not None:
            yield frame
        while True:
            item: str | object | None
            try:
                item = await asyncio.wait_for(queue.get(), live.heartbeat)
            except TimeoutError:
                item = None
            if item is CLOSED:
                return
            if (frame := live.live_frame(item)) is not None:
                yield frame
    finally:
        await live.subscription.close()


def _refs_of(refs_by_topic: dict[str, list[str]], topics: Iterable[object]) -> list[str]:
    """The refs of `topics`, each once, in the order the topics name them."""
    return list(
        dict.fromkeys(ref for topic in topics if isinstance(topic, str) for ref in refs_by_topic.get(topic, ()))
    )


def _frame(event: str, id_: int, data: str = "", retry: int | None = None) -> bytes:
    # SSE dispatches no event without a data line, so every frame has one, empty or not.
    lines = [] if retry is None else [f"retry: {retry}"]
    lines += [f"id: {id_}", f"event: {event}", f"data: {data}" if data else "data:"]
    return ("\n".join(lines) + "\n\n").encode()
