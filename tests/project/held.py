"""Streams whose bytes a test holds back, as a client too slow to drain them does: the
stream's `send` doesn't return, so the stream view stops taking topics from its queue
(docs/spec/acceptance.md#fault-injection, "a client too slow to drain its queue").

`held` wraps the test project's ASGI application, and `POST /streams/hold/` holds
(`held=1`) or releases (`held=0`) every stream's body this process sends. Held here rather
than in the network, nothing buffers the frames sent meanwhile: the stream view blocks on
its first one.
"""

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from typing import Any

from django.http import HttpRequest
from django.http import HttpResponse
from django.views.decorators.http import require_POST

Scope = dict[str, Any]
Message = Mapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
Application = Callable[[Scope, Receive, Send], Awaitable[None]]

STREAM_PATH = "/_live/stream/"

# Set while nothing is held. A process serves on one event loop, which the event binds to.
_released = asyncio.Event()
_released.set()


def held(application: Application) -> Application:
    """`application`, each of whose stream responses sends its body only while nothing is held."""

    async def holding(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != STREAM_PATH:
            await application(scope, receive, send)
            return

        async def send_when_released(message: Message) -> None:
            if message["type"] == "http.response.body":
                await _released.wait()
            await send(message)

        await application(scope, receive, send_when_released)

    return holding


@require_POST
async def hold_streams(request: HttpRequest) -> HttpResponse:
    """Holds every stream's body when `held` is "1", else releases it: on the event loop,
    since the event isn't thread-safe."""
    if request.POST["held"] == "1":
        _released.clear()
        return HttpResponse("held")
    _released.set()
    return HttpResponse("released")
