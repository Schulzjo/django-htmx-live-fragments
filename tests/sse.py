"""Reading server-sent events from a stream response (docs/spec/wire-format.md#frames).

`parse` splits bytes into frames as EventSource does. `StreamReader` reads an open
`AsyncClient` response frame by frame, `HttpStream` reads one from a real server over
HTTP, and `AsgiConnection` drives Django's `ASGIHandler` as an ASGI server does, recording
every message it sends.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import time
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any
from typing import Self
from urllib.parse import urlsplit

from django.core.handlers.asgi import ASGIHandler

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from collections.abc import Mapping
    from types import TracebackType

    from django.http.response import HttpResponseBase

# Long enough for a loaded CI runner; a frame that is due arrives in milliseconds.
TIMEOUT = 2.0


def now_ms() -> int:
    """The current time as the stream reads it: a `since` no catch-up rule refuses."""
    return int(time.time() * 1000)


@dataclass
class Frame:
    """One event block: each field's value, `None` when the block has no such line."""

    raw: bytes
    fields: dict[str, list[str]] = field(default_factory=dict)

    def _one(self, name: str) -> str | None:
        values = self.fields.get(name)
        return None if values is None else values[-1]

    @property
    def event(self) -> str | None:
        return self._one("event")

    @property
    def id(self) -> str | None:
        return self._one("id")

    @property
    def retry(self) -> str | None:
        return self._one("retry")

    @property
    def data(self) -> str | None:
        """The data lines joined by newlines, as EventSource dispatches them."""
        values = self.fields.get("data")
        return None if values is None else "\n".join(values)


def parse_frame(raw: bytes) -> Frame:
    """One block, without its blank line, read field by field as the SSE format does."""
    frame = Frame(raw=raw)
    for line in raw.decode("utf-8").split("\n"):
        if not line or line.startswith(":"):
            continue
        name, colon, value = line.partition(":")
        if colon and value.startswith(" "):
            value = value[1:]
        frame.fields.setdefault(name, []).append(value)
    return frame


def split_frames(buffer: bytes) -> tuple[list[bytes], bytes]:
    """The complete blocks in `buffer`, and what is left after the last one."""
    *blocks, rest = buffer.split(b"\n\n")
    return blocks, rest


class StreamReader:
    """Frames read from an `AsyncClient` stream response while it stays open."""

    def __init__(self, response: HttpResponseBase) -> None:
        self.response = response
        self._chunks: AsyncIterator[bytes] = aiter(response.streaming_content)  # type: ignore[attr-defined]
        self._buffer = b""
        self._blocks: list[bytes] = []
        self.ended = False

    async def frame(self, within: float = TIMEOUT) -> Frame:
        """The next frame; `TimeoutError` if none comes `within` seconds, `EOFError` if the stream ends.

        A timeout cancels the read inside the body, so it also ends the stream.
        """
        async with asyncio.timeout(within):
            while not self._blocks:
                chunk = await self._next_chunk()
                blocks, self._buffer = split_frames(self._buffer + chunk)
                self._blocks.extend(blocks)
        return parse_frame(self._blocks.pop(0))

    async def chunk(self, within: float = TIMEOUT) -> bytes:
        """The next chunk exactly as the view yielded it."""
        async with asyncio.timeout(within):
            return await self._next_chunk()

    async def _next_chunk(self) -> bytes:
        try:
            return await anext(self._chunks)
        except StopAsyncIteration:
            self.ended = True
            raise EOFError from None

    async def close(self) -> None:
        """Leave as a client does: the read in progress is cancelled inside the body."""
        if self.ended:
            return
        task = asyncio.ensure_future(anext(self._chunks))
        await asyncio.sleep(0.01)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
            await task


class HttpStream:
    """A stream response read frame by frame over a real HTTP connection, with the standard library."""

    def __init__(self, url: str, headers: Mapping[str, str] | None = None, within: float = TIMEOUT) -> None:
        parts = urlsplit(url)
        self.connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=within)
        try:
            self.connection.request("GET", f"{parts.path}?{parts.query}", headers=dict(headers or {}))
            self.response = self.connection.getresponse()
        except BaseException:
            self.connection.close()
            raise
        self.status = self.response.status
        self._buffer = b""
        self._blocks: list[bytes] = []

    def frame(self, within: float = TIMEOUT) -> Frame:
        """The next frame; `TimeoutError` if none comes `within` seconds, `EOFError` if the stream ends.

        A timeout can stop inside a chunk, so it also closes the connection.
        """
        deadline = time.monotonic() + within
        while not self._blocks:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.connection.sock is None:
                self.close()
                raise TimeoutError if remaining <= 0 else EOFError
            self.connection.sock.settimeout(remaining)
            try:
                chunk = self.response.read1(65536)
            except TimeoutError:
                self.close()
                raise
            except (http.client.IncompleteRead, ConnectionError):
                # A server that stops cuts the body short, or resets the connection.
                self.close()
                raise EOFError from None
            if not chunk:
                raise EOFError
            blocks, self._buffer = split_frames(self._buffer + chunk)
            self._blocks.extend(blocks)
        return parse_frame(self._blocks.pop(0))

    def close(self) -> None:
        """Leave as a client does: the connection closes."""
        self.connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.close()


class AsgiConnection:
    """One GET through Django's `ASGIHandler`, recording every message it sends."""

    def __init__(self, url: str, headers: list[tuple[bytes, bytes]] | None = None) -> None:
        path, _, query = url.partition("?")
        self.scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
            "headers": [(b"host", b"testserver"), *(headers or [])],
        }
        self.messages: list[Mapping[str, Any]] = []
        self._requested = False
        self._disconnected = asyncio.Event()
        self._sent = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.task = asyncio.ensure_future(ASGIHandler()(self.scope, self._receive, self._send))

    async def _receive(self) -> dict[str, Any]:
        if not self._requested:
            self._requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self._disconnected.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: Mapping[str, Any]) -> None:
        self.messages.append(message)
        self._sent.set()

    async def message(self, kind: str, index: int = 0, within: float = TIMEOUT) -> Mapping[str, Any]:
        """The `index`-th message of type `kind`, waiting for it to be sent."""
        async with asyncio.timeout(within):
            while True:
                of_kind = [m for m in self.messages if m["type"] == kind]
                if len(of_kind) > index:
                    return of_kind[index]
                self._sent.clear()
                await self._sent.wait()

    async def disconnect(self) -> None:
        """Leave, and wait for the handler to finish."""
        self._disconnected.set()
        if self.task is not None:
            async with asyncio.timeout(TIMEOUT):
                await self.task
