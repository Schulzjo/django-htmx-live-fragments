"""The stream: the refs a connect may see, subscribed before its first byte, and its frames.

See docs/spec/stream.md#the-stream-view and docs/spec/wire-format.md#frames. Times are in
milliseconds.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.http import StreamingHttpResponse

from django_live_fragments import conf
from django_live_fragments.backends import get_backend
from django_live_fragments.backends.base import CLOSED
from django_live_fragments.fragments import fragment_class
from django_live_fragments.fragments import key_is_well_formed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from django.http import HttpRequest

    from django_live_fragments.backends.base import Backend
    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.fragments import LiveFragment

SINCE_FORMAT = re.compile(r"[0-9]{1,15}")
# EventSource's reconnect delay, randomised so that a worker's streams don't all return at once.
RETRY_MS = (1_000, 10_000)


def parse_since(value: str | None) -> int | None:
    """`since` as milliseconds, or `None` when it is missing or malformed."""
    if value is None or SINCE_FORMAT.fullmatch(value) is None:
        return None
    return int(value)


async def connect(request: HttpRequest, refs: list[str], since: int | None) -> StreamingHttpResponse:
    """The stream for `refs`, subscribed to their topics before it is returned."""
    # request.user loads the session lazily, which async code may not do.
    refs_by_topic = await sync_to_async(_refs_by_topic)(request, refs)
    heartbeat = conf.live_settings().HEARTBEAT_SECONDS
    backend = get_backend()
    subscription = await backend.subscribe(list(refs_by_topic))
    # Nothing awaits from here to the body's `try`, so nothing can end the connect between them.
    response = StreamingHttpResponse(
        _frames(subscription, backend, refs_by_topic, since, heartbeat),
        content_type="text/event-stream",
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    # GZipMiddleware compresses a streaming response that names no encoding, and on Django
    # 6.0 without flushing, so no frame would leave the server.
    response["Content-Encoding"] = "identity"
    return response


def _refs_by_topic(request: HttpRequest, refs: list[str]) -> dict[str, list[str]]:
    """Each topic of the refs the request may see, and those refs, in the order sent."""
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


async def _frames(
    subscription: Subscription,
    backend: Backend,
    refs_by_topic: dict[str, list[str]],
    since: int | None,
    heartbeat: float,
) -> AsyncIterator[bytes]:
    try:
        # A spread of reconnects, not a secret.
        retry = random.randint(*RETRY_MS)  # noqa: S311
        yield _frame("heartbeat", 0 if since is None else since, retry=retry)
        while True:
            try:
                item = await asyncio.wait_for(subscription.queue.get(), heartbeat)
            except TimeoutError:
                yield _frame("heartbeat", backend.confirmed_time())
                continue
            if item is CLOSED:
                return
            # Of the markers, only CLOSED is acted on; a marker names no ref.
            refs = refs_by_topic.get(item) if isinstance(item, str) else None
            if refs:
                yield _frame("refresh", backend.confirmed_time(), json.dumps(refs))
    finally:
        await subscription.close()


def _frame(event: str, id_: int, data: str = "", retry: int | None = None) -> bytes:
    # SSE dispatches no event without a data line, so every frame has one, empty or not.
    lines = [] if retry is None else [f"retry: {retry}"]
    lines += [f"id: {id_}", f"event: {event}", f"data: {data}" if data else "data:"]
    return ("\n".join(lines) + "\n\n").encode()
