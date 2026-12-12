"""The load driver: many SSE clients without a browser, on the standard library's asyncio.

A `Crowd` opens streams on one worker, each its own HTTP/1.1 connection as an EventSource
opens it, and keeps reading every frame each one gets until it is closed. A stream counts
as open once its first frame has come: then it is subscribed (docs/spec/stream.md). A
crowd of viewers also refreshes as the client does on `refresh`: each listed ref after
0 to 250 ms of jitter (docs/spec/client.md#refreshing), its swap's end being the last byte of
the refresh view's response. As a browser does, each viewer sends its refreshes on a
connection it keeps open, made when its stream opens. The helpers before it make the data the streams name through
the worker, as every test in another process than the server does (tests/workers.py).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import http.client
import json
import math
import random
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
    from collections.abc import Coroutine
    from types import TracebackType
    from typing import Any

    from tests.workers import Worker

STREAM = "/_live/stream/"
# Many streams connect at once on a loaded runner: a first frame comes in milliseconds alone.
FIRST_FRAME_SECONDS = 60
# The client's jitter before it refreshes a ref listed in `refresh` (docs/spec/client.md#refreshing).
JITTER_SECONDS = 0.25
# The client's wait for a refresh's response (docs/spec/client.md#refreshing).
REFRESH_SECONDS = 30


def run(scenario: Coroutine[Any, Any, None]) -> None:
    """Runs `scenario` to its end in a thread of its own, with an event loop of its own: a
    test that drives a browser leaves Playwright's loop running in this one."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as thread:
        thread.submit(asyncio.run, scenario).result()


def quantile(values: list[float], q: float) -> float:
    """`values` at quantile `q` (0.5 for the median), by nearest rank."""
    ordered = sorted(values)
    return ordered[max(math.ceil(q * len(ordered)) - 1, 0)]


def refresh_path(ref: str) -> str:
    """The refresh view's URL for `ref`, as the wrapper's `hx-get` names it."""
    name, _, key = ref.partition(":")
    return f"/_live/f/{name}/{key}/" if key else f"/_live/f/{name}/"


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


def rename_timed(worker: Worker, pk: int, title: str) -> float:
    """Renames the note through `worker`: when the write committed, in ms since the epoch,
    where a latency starts (docs/spec/acceptance.md#capacity-and-endurance)."""
    status, body = worker.post(f"/notes/{pk}/rename/timed/", {"title": title})
    assert status == HTTPStatus.OK, body
    return float(body)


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


@dataclass(frozen=True)
class Refreshed:
    """One refresh a viewer made: its ref; `trigger`, how many `refresh` frames its stream had
    got before the one it answers (0 for the first); the response's status, whether the
    refresh view marked it, and when its last byte came, in ms since the epoch (`None` if it
    never did); `error`, what failed if it did."""

    ref: str
    trigger: int
    status: int
    marked: bool
    ended_at: float | None
    error: str | None = None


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
    # A viewer's connection for its refreshes, one request at a time.
    refreshing: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
    one_at_a_time: asyncio.Lock = field(default_factory=asyncio.Lock)


class Crowd:
    """Streams on the worker at `base_url`, all sent `cookie` as their `Cookie` header if given."""

    def __init__(self, base_url: str, cookie: str | None = None, *, viewers: bool = False) -> None:
        parts = urlsplit(base_url)
        self.host = parts.hostname or ""
        self.port = parts.port or 80
        self.cookie = cookie
        self.viewers = viewers
        self.clients: list[Client] = []
        self.refreshed: list[Refreshed] = []
        self._refreshing: set[asyncio.Task[None]] = set()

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
        if self.viewers:
            client.refreshing = await asyncio.open_connection(self.host, self.port)
        client.task = asyncio.ensure_future(self._drain(client, frames))
        return client

    async def _drain(self, client: Client, frames: AsyncIterator[Frame]) -> None:
        refreshes = 0
        async for frame in frames:
            client.frames.append(frame)
            if self.viewers and frame.event == "refresh" and frame.data:
                for ref in json.loads(frame.data):
                    task = asyncio.ensure_future(self._refresh(client, ref, refreshes))
                    self._refreshing.add(task)
                    task.add_done_callback(self._refreshing.discard)
                refreshes += 1
        client.ended = True

    async def _refresh(self, client: Client, ref: str, trigger: int) -> None:
        await asyncio.sleep(random.uniform(0, JITTER_SECONDS))  # noqa: S311 (jitter, not a secret)
        status, marked, ended_at, error = 0, False, None, None
        async with client.one_at_a_time:
            try:
                if client.refreshing is None:
                    client.refreshing = await asyncio.open_connection(self.host, self.port)
                reader, writer = client.refreshing
                cookie = f"Cookie: {self.cookie}\r\n" if self.cookie else ""
                request = (
                    f"GET {refresh_path(ref)} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\nHX-Request: true\r\n"
                    f"{cookie}\r\n"
                )
                writer.write(request.encode("latin-1"))
                async with asyncio.timeout(REFRESH_SECONDS):
                    status, headers = await _head_fields(reader)
                    kept = await _whole_body(reader, headers)
                ended_at = time.time() * 1000
                marked = headers.get("lf-response") == "1"
                if not kept:
                    writer.close()
                    client.refreshing = None
            except (TimeoutError, OSError, ValueError, IndexError, asyncio.IncompleteReadError) as failed:
                error = repr(failed)
                if client.refreshing is not None:
                    client.refreshing[1].close()
                client.refreshing = None
            finally:
                self.refreshed.append(Refreshed(ref, trigger, status, marked, ended_at, error))

    async def settle(self, seconds: float = REFRESH_SECONDS) -> None:
        """Waits for every refresh under way, for at most `seconds`."""
        if self._refreshing:
            await asyncio.wait(set(self._refreshing), timeout=seconds)

    def ended(self) -> list[str]:
        """The paths of the streams the server has ended."""
        return [client.path for client in self.clients if client.ended]

    def connect_seconds(self, q: float) -> float:
        """The time to open a stream at quantile `q` (0.5 for the median), by nearest rank."""
        return quantile([client.connect_seconds for client in self.clients], q)

    async def close(self) -> None:
        """Leaves as a closed tab does: every connection closes."""
        for task in self._refreshing:
            task.cancel()
        for client in self.clients:
            if client.task is not None:
                client.task.cancel()
            client.writer.close()
            if client.refreshing is not None:
                client.refreshing[1].close()
        for client in self.clients:
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                if client.task is not None:
                    await client.task
                await client.writer.wait_closed()
                if client.refreshing is not None:
                    await client.refreshing[1].wait_closed()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()


async def _head(reader: asyncio.StreamReader) -> tuple[int, bool]:
    """The response's status, and whether its body is chunked."""
    status, headers = await _head_fields(reader)
    return status, "chunked" in headers.get("transfer-encoding", "").lower()


async def _head_fields(reader: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
    """The response's status, and its headers by lower-case name."""
    status_line = await reader.readline()
    status = int(status_line.split()[1])
    headers = {}
    while (line := await reader.readline()) not in {b"\r\n", b""}:
        name, _, value = line.decode("latin-1").partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers


async def _whole_body(reader: asyncio.StreamReader, headers: dict[str, str]) -> bool:
    """Reads a response's whole body: whether the connection can carry another request."""
    if "content-length" in headers:
        await reader.readexactly(int(headers["content-length"]))
    elif "chunked" in headers.get("transfer-encoding", "").lower():
        while size := int((await reader.readline()).split(b";")[0], 16):
            await reader.readexactly(size + 2)
        while (await reader.readline()) not in {b"\r\n", b""}:
            pass
    else:
        await reader.read()
        return False
    return headers.get("connection", "").lower() != "close"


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
