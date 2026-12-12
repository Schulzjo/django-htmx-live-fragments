"""The load driver: many SSE clients without a browser, on the standard library's asyncio.

A `Crowd` opens streams on one worker, each its own HTTP/1.1 connection as an EventSource
opens it, and keeps reading every frame each one gets until it is closed. A stream counts
as open once its first frame has come: then it is subscribed (docs/spec/stream.md). The
helpers before it make the data the streams name through the worker, as every test in
another process than the server does (tests/workers.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import math
import time
import uuid
from dataclasses import dataclass
from dataclasses import field
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Self
from urllib.parse import urlencode
from urllib.parse import urlsplit

from tests.sse import Frame
from tests.sse import now_ms
from tests.sse import parse_frame
from tests.sse import split_frames
from tests.workers import REQUEST_SECONDS
from tests.workers import create_note

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from types import TracebackType

    from tests.workers import Worker

STREAM = "/_live/stream/"
# Many streams connect at once on a loaded runner: a first frame comes in milliseconds alone.
FIRST_FRAME_SECONDS = 60


def stream_path(refs: list[str]) -> str:
    """The stream URL of a page showing `refs`, rendered now."""
    return f"{STREAM}?{urlencode([*(('f', ref) for ref in refs), ('since', str(now_ms()))])}"


def create_notes(worker: Worker, count: int) -> list[int]:
    """`count` new notes, their pks."""
    return [create_note(worker) for _ in range(count)]


def create_rooms(worker: Worker, count: int, member: str) -> list[int]:
    """`count` new rooms whose one member is the user `member`, their pks."""
    rooms = []
    for _ in range(count):
        status, body = worker.post("/rooms/", {"name": uuid.uuid4().hex, "members": member})
        assert status == HTTPStatus.CREATED, body
        rooms.append(int(body))
    return rooms


def log_in(worker: Worker, username: str) -> str:
    """Logs in as `username`: the `Cookie` header of the session."""
    parts = urlsplit(worker.url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=REQUEST_SECONDS)
    try:
        connection.request("POST", f"/users/{username}/login/")
        response = connection.getresponse()
        response.read()
        assert response.status == HTTPStatus.OK
        cookies = [value.partition(";")[0] for name, value in response.getheaders() if name.lower() == "set-cookie"]
    finally:
        connection.close()
    assert cookies, "the log-in set no cookie"
    return "; ".join(cookies)


@dataclass
class Client:
    """One open stream: how long it took to open, and every frame it has got since."""

    path: str
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    body: AsyncIterator[bytes]
    connect_seconds: float
    frames: list[Frame] = field(default_factory=list)
    ended: bool = False
    task: asyncio.Task[None] | None = None


class Crowd:
    """Streams on the worker at `base_url`, all sent `cookie` as their `Cookie` header if given."""

    def __init__(self, base_url: str, cookie: str | None = None) -> None:
        parts = urlsplit(base_url)
        self.host = parts.hostname or ""
        self.port = parts.port or 80
        self.cookie = cookie
        self.clients: list[Client] = []

    async def open(self, paths: list[str], concurrency: int) -> None:
        """Opens a stream of each path, at most `concurrency` connecting at once, and returns
        once every one has got its first frame. A refused stream fails the call."""
        slots = asyncio.Semaphore(concurrency)

        async def one(path: str) -> None:
            async with slots:
                self.clients.append(await self._connect(path))

        async with asyncio.TaskGroup() as group:
            for path in paths:
                group.create_task(one(path))

    async def _connect(self, path: str) -> Client:
        started = time.monotonic()
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            cookie = f"Cookie: {self.cookie}\r\n" if self.cookie else ""
            request = (
                f"GET {path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\nAccept: text/event-stream\r\n{cookie}\r\n"
            )
            writer.write(request.encode("latin-1"))
            async with asyncio.timeout(FIRST_FRAME_SECONDS):
                status, chunked = await _head(reader)
                assert status == HTTPStatus.OK, f"{path}: {status}"
                client = Client(path, reader, writer, _body(reader, chunked=chunked), 0.0)
                frames = _frames(client.body)
                client.frames.append(await anext(frames))
        except BaseException:
            writer.close()
            raise
        client.connect_seconds = time.monotonic() - started
        client.task = asyncio.ensure_future(self._drain(client, frames))
        return client

    async def _drain(self, client: Client, frames: AsyncIterator[Frame]) -> None:
        async for frame in frames:
            client.frames.append(frame)
        client.ended = True

    def ended(self) -> list[str]:
        """The paths of the streams the server has ended."""
        return [client.path for client in self.clients if client.ended]

    def connect_seconds(self, quantile: float) -> float:
        """The time to open a stream at `quantile` (0.5 for the median), by nearest rank."""
        ordered = sorted(client.connect_seconds for client in self.clients)
        return ordered[max(math.ceil(quantile * len(ordered)) - 1, 0)]

    async def close(self) -> None:
        """Leaves as a closed tab does: every connection closes."""
        for client in self.clients:
            if client.task is not None:
                client.task.cancel()
            client.writer.close()
        for client in self.clients:
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                if client.task is not None:
                    await client.task
                await client.writer.wait_closed()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()


async def _head(reader: asyncio.StreamReader) -> tuple[int, bool]:
    """The response's status, and whether its body is chunked."""
    status_line = await reader.readline()
    status = int(status_line.split()[1])
    chunked = False
    while (line := await reader.readline()) not in {b"\r\n", b""}:
        name, _, value = line.decode("latin-1").partition(":")
        if name.strip().lower() == "transfer-encoding" and "chunked" in value.lower():
            chunked = True
    return status, chunked


async def _body(reader: asyncio.StreamReader, *, chunked: bool) -> AsyncIterator[bytes]:
    """The body's bytes as they come, until it ends."""
    if not chunked:
        while data := await reader.read(65536):
            yield data
        return
    with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError, ValueError):
        while size := int((await reader.readline()).split(b";")[0], 16):
            yield (await reader.readexactly(size + 2))[:-2]


async def _frames(body: AsyncIterator[bytes]) -> AsyncIterator[Frame]:
    buffer = b""
    async for data in body:
        blocks, buffer = split_frames(buffer + data)
        for block in blocks:
            yield parse_frame(block)
