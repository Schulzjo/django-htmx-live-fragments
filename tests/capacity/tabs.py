"""Tabs: the load driver's clients that act as client.js does for a page of one fragment.

The outage, restart and rotation rows (docs/spec/acceptance.md#capacity-and-endurance)
count on what a page does after a fault, so each `Tab` does what the client and its
EventSource do (docs/spec/client.md, docs/spec/stream.md#stream-lifecycle):

- it renders its fragment through the refresh view, and streams from that render's
  `data-lf-at`;
- when its stream ends, it waits the last `retry:` it got and connects to the same URL
  again with `Last-Event-ID`, as EventSource does; a refused stream is reopened from the
  last id after a random 1 to 10 s, doubled per refusal up to 60 s, as the client does;
- on `rotate` it hands over: it opens a new stream from its last id, goes on reading the
  old one until the new one's first frame, and then closes the old one;
- on `refresh` it refreshes after 0 to 250 ms of jitter, on `refresh-all` after 0 to 5 s,
  one request in flight and one pending, on one connection it keeps open, as a browser
  does; a kept connection the server has closed is opened again for that request.

It shows the version of its last marked 200 (`data-lf-version`), and records when that
changed, each refresh, each reconnect and each rotation, all by `time.monotonic()`.

`Tabs.verify` checks a tab as verify mode does (docs/spec/client.md#verify-mode), the oracle
the soak runs throughout.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import random
import re
import time
from dataclasses import dataclass
from dataclasses import field
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Self
from urllib.parse import urlencode
from urllib.parse import urlsplit

from django_live_fragments import conf
from tests.capacity import driver

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Coroutine
    from types import TracebackType
    from typing import Any

    from tests.sse import Frame

# The client's spread of the refreshes after `refresh-all` (docs/spec/client.md#refreshing).
SPREAD_SECONDS = 5.0
# The client's reopen of a refused stream: a random 1 to 10 s, doubled per consecutive
# refusal up to 60 s (docs/spec/client.md#reconnecting).
REOPEN_FIRST_SECONDS = (1.0, 10.0)
REOPEN_AT_MOST_SECONDS = 60.0
# Verify mode's wait (docs/spec/client.md#verify-mode): T, then until the stream sends an id
# more than `CATCH_UP_MARGIN` past the fetched render's `data-lf-at`; the check is discarded
# if none has come 5 s after the healthy stream's bound, counted from the fetch.
T_SECONDS = 15.0
MARGIN_MS = conf.CATCH_UP_MARGIN * 1000
GIVE_UP_SECONDS = conf.Settings.HEARTBEAT_SECONDS + conf.LIVENESS_INTERVAL + conf.CATCH_UP_MARGIN + 5
_VERSION = re.compile(rb'data-lf-version="([^"]*)"')
_RENDERED_AT = re.compile(rb'data-lf-at="([0-9]+)"')


def reopen_delay(refusals: int) -> float:
    """The client's wait before it reopens a stream refused `refusals` + 1 times in a row."""
    return min(random.uniform(*REOPEN_FIRST_SECONDS) * 2.0**refusals, REOPEN_AT_MOST_SECONDS)  # noqa: S311 (jitter)


@dataclass(frozen=True)
class Refresh:
    """One refresh a tab made: what caused it (`refresh` or `refresh-all`), when its request
    was sent and when its last byte came (`None` if it never did), its status, and what
    failed, if anything did."""

    cause: str
    started_at: float
    ended_at: float | None
    status: int
    error: str | None = None


@dataclass
class Reconnect:
    """EventSource's retry of a stream that ended: when it ended, the `retry:` waited, when
    the retry was sent, and when a stream opened again (`None` until one has)."""

    dropped_at: float
    retry: float
    requested_at: float
    opened_at: float | None = None


@dataclass(frozen=True)
class Check:
    """One check verify mode made of a tab: its outcome, the version the tab showed when it
    was picked, the version the fetch rendered (`None` if no marked 200 came), and the
    database's version of the ref read before and after the fetch, if asked for.

    The outcomes: `not picked` (a refresh in flight or pending, the last one failed, or no
    stream open), `ended` (no marked 200), `fresh` (the versions agree), and after the wait
    `caught up` (the tab shows another version), `reported` (it still shows the recorded
    one), `refreshing` (it does, with a refresh in flight or pending, which is the refresh
    path's to finish) or `discarded` (the stream changed, or no id came in time)."""

    ref: str
    outcome: str
    recorded: str | None = None
    fetched: str | None = None
    database: tuple[str | None, str | None] | None = None

    @property
    def differs_from_database(self) -> bool:
        """The fetched render shows another version than the database gave both before and
        after the fetch: a fresh render that is itself wrong."""
        if self.fetched is None or self.database is None:
            return False
        before, after = self.database
        return before == after and self.fetched != before


@dataclass
class _Stream:
    writer: asyncio.StreamWriter
    frames: AsyncIterator[Frame]


@dataclass
class Tab:
    """One page showing `ref`."""

    ref: str
    shown: str | None = None
    changed_at: float | None = None
    rendered_at: int = 0
    last_id: str | None = None
    retry: float | None = None
    rotations: int = 0
    refresh_alls: list[float] = field(default_factory=list)
    refreshes: list[Refresh] = field(default_factory=list)
    reconnects: list[Reconnect] = field(default_factory=list)
    refused: int = 0
    connection: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
    in_flight: bool = False
    dirty: bool = False
    # Refreshes started and not yet ended, their jitter included.
    pending: int = 0
    # Streams it has had, and whether one is open now.
    streams: int = 0
    streaming: bool = False


class Tabs:
    """Tabs on the worker at `base_url`."""

    def __init__(self, base_url: str) -> None:
        parts = urlsplit(base_url)
        self.host = parts.hostname or ""
        self.port = parts.port or 80
        self.tabs: list[Tab] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._streams: dict[int, _Stream] = {}

    async def open(self, refs: list[str], concurrency: int) -> None:
        """Renders a tab of each ref and opens its stream, at most `concurrency` at once, and
        returns once every stream has got its first frame. A refused stream fails the call."""
        slots = asyncio.Semaphore(concurrency)

        async def one(ref: str) -> None:
            async with slots:
                tab = Tab(ref)
                await self._render(tab)
                path = self._path(tab, tab.rendered_at)
                stream, first = await self._connect(path, None)
                assert stream is not None, f"{path}: refused"
                assert first is not None
                self.tabs.append(tab)
                self._start(self._live(tab, path, stream, first))

        async with asyncio.TaskGroup() as group:
            for ref in refs:
                group.create_task(one(ref))

    def _start(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _path(self, tab: Tab, since: int | str) -> str:
        return f"{driver.STREAM}?{urlencode([('f', tab.ref), ('since', str(since))])}"

    async def _connect(self, path: str, last_event_id: str | None) -> tuple[_Stream | None, Frame | None]:
        """A stream of `path` once its first frame has come; none if it was refused."""
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            resumed = f"Last-Event-ID: {last_event_id}\r\n" if last_event_id is not None else ""
            head = f"GET {path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\nAccept: text/event-stream\r\n"
            writer.write(f"{head}{resumed}\r\n".encode("latin-1"))
            async with asyncio.timeout(driver.FIRST_FRAME_SECONDS):
                status, chunked = await driver._head(reader)  # noqa: SLF001
                if status != HTTPStatus.OK:
                    writer.close()
                    return None, None
                frames = driver._frames(driver._body(reader, chunked=chunked))  # noqa: SLF001
                first = await anext(frames)
        except BaseException:
            writer.close()
            raise
        return _Stream(writer, frames), first

    async def _live(self, tab: Tab, path: str, stream: _Stream, first: Frame) -> None:
        self._take(tab, first)
        while True:
            self._streams[id(tab)] = stream
            tab.streams += 1
            tab.streaming = True
            rotated, refused = None, False
            async for frame in stream.frames:
                self._take(tab, frame)
                if frame.event == "rotate":
                    rotated = await self._hand_over(tab, stream)
                    refused = rotated is None
                    break
            if rotated is not None:
                stream = rotated
                continue
            tab.streaming = False
            stream.writer.close()
            stream = await self._retry(tab, path, refused=refused)

    async def _hand_over(self, tab: Tab, old: _Stream) -> _Stream | None:
        """The new stream, once open, the old one read until then and closed; none if the new
        one was refused, which the client reopens as any refused stream."""
        assert tab.last_id is not None

        async def read_old() -> None:
            with contextlib.suppress(OSError, ValueError, IndexError):
                async for frame in old.frames:
                    self._take(tab, frame)

        reading = asyncio.ensure_future(read_old())
        new: _Stream | None = None
        try:
            # In this task: a cancel while it connects closes the new stream (`_connect`).
            new, first = await self._connect_or_refused(self._path(tab, tab.last_id), None)
        finally:
            reading.cancel()
        try:
            # Waiting passes a cancel of this task on, where awaiting `reading` would swallow it.
            await asyncio.wait({reading})
        except asyncio.CancelledError:
            if new is not None:
                new.writer.close()
            raise
        if new is None or first is None:
            tab.refused += 1
            return None
        old.writer.close()
        tab.rotations += 1
        self._take(tab, first)
        return new

    async def _retry(self, tab: Tab, path: str, *, refused: bool) -> _Stream:
        """A stream again after one ended. EventSource retries its URL after `retry:`, with
        `Last-Event-ID`, and again after each connection that fails. A refused stream (a
        non-200, or a refused handover) is reopened by the client from the last id, a new
        stream, after a random 1 to 10 s doubled per consecutive refusal up to 60 s."""
        dropped = time.monotonic()
        retry = tab.retry if tab.retry is not None else 0.0
        url, resumed = path, tab.last_id
        reconnect: Reconnect | None = None
        refusals = 0
        while True:
            if refused:
                await asyncio.sleep(reopen_delay(refusals))
                refusals += 1
                url, resumed = self._path(tab, tab.last_id or tab.rendered_at), None
            else:
                await asyncio.sleep(retry)
            if reconnect is None:
                reconnect = Reconnect(dropped, retry, time.monotonic())
                tab.reconnects.append(reconnect)
            try:
                stream, first = await self._connect(url, resumed)
            except (OSError, TimeoutError, ValueError, IndexError, StopAsyncIteration):
                refused = False
                continue
            if stream is None or first is None:
                tab.refused += 1
                refused = True
                continue
            reconnect.opened_at = time.monotonic()
            self._take(tab, first)
            return stream

    async def _connect_or_refused(self, path: str, last_event_id: str | None) -> tuple[_Stream | None, Frame | None]:
        try:
            return await self._connect(path, last_event_id)
        except (OSError, TimeoutError, ValueError, IndexError, StopAsyncIteration):
            return None, None

    def _take(self, tab: Tab, frame: Frame) -> None:
        if frame.id is not None:
            tab.last_id = frame.id
        if frame.retry is not None:
            tab.retry = int(frame.retry) / 1000
        if frame.event == "refresh" and frame.data and tab.ref in json.loads(frame.data):
            tab.pending += 1
            self._start(self._refresh_after(tab, random.uniform(0, driver.JITTER_SECONDS), "refresh"))  # noqa: S311
        elif frame.event == "refresh-all":
            tab.refresh_alls.append(time.monotonic())
            tab.pending += 1
            self._start(self._refresh_after(tab, random.uniform(0, SPREAD_SECONDS), "refresh-all"))  # noqa: S311

    async def _refresh_after(self, tab: Tab, delay: float, cause: str) -> None:
        try:
            await asyncio.sleep(delay)
            if tab.in_flight:
                tab.dirty = True
                return
            tab.in_flight = True
            try:
                while True:
                    tab.dirty = False
                    tab.refreshes.append(await self._fetch(tab, cause))
                    if not tab.dirty:
                        break
            finally:
                tab.in_flight = False
        finally:
            tab.pending -= 1

    async def _render(self, tab: Tab) -> None:
        refreshed = await self._fetch(tab, "render")
        assert refreshed.status == HTTPStatus.OK, f"{tab.ref}: {refreshed}"

    async def _fetch(self, tab: Tab, cause: str) -> Refresh:
        """One refresh of the tab's fragment; the version it shows if a marked 200 came."""
        started = time.monotonic()
        for attempt in range(2):
            kept = tab.connection is not None
            try:
                status, body = await self._get(tab)
            except (TimeoutError, OSError, ValueError, IndexError, asyncio.IncompleteReadError) as failed:
                if tab.connection is not None:
                    tab.connection[1].close()
                    tab.connection = None
                if kept and attempt == 0:
                    continue  # a kept connection the server closed: a browser sends it again
                return Refresh(cause, started, None, 0, repr(failed))
            break
        ended = time.monotonic()
        if status == HTTPStatus.OK and body is not None:
            if found := _VERSION.search(body):
                version = html.unescape(found.group(1).decode())
                if version != tab.shown:
                    tab.shown, tab.changed_at = version, ended
            if cause == "render" and (at := _RENDERED_AT.search(body)):
                tab.rendered_at = int(at.group(1))
        return Refresh(cause, started, ended, status)

    async def _get(self, tab: Tab) -> tuple[int, bytes | None]:
        """The refresh view's status and, when marked, its body, on the tab's kept connection."""
        if tab.connection is None:
            tab.connection = await asyncio.open_connection(self.host, self.port)
        reader, writer = tab.connection
        head = f"GET {driver.refresh_path(tab.ref)} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
        writer.write(f"{head}HX-Request: true\r\n\r\n".encode("latin-1"))
        async with asyncio.timeout(driver.REFRESH_SECONDS):
            status, headers = await driver._head_fields(reader)  # noqa: SLF001
            body = await _read_body(reader, headers)
        if headers.get("connection", "").lower() == "close" or "content-length" not in headers:
            writer.close()
            tab.connection = None
        return status, body if headers.get("lf-response") == "1" else None

    async def verify(
        self,
        tab: Tab,
        *,
        wait: float = T_SECONDS,
        give_up: float = GIVE_UP_SECONDS,
        versions: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> Check:
        """One check of `tab` as verify mode makes it (docs/spec/client.md#verify-mode), with
        the database's version read before and after the fetch by `versions`, if given."""
        if not tab.streaming or tab.pending or _failing(tab):
            return Check(tab.ref, "not picked")
        recorded, streams = tab.shown, tab.streams
        before = await versions(tab.ref) if versions is not None else None
        fetched_at = time.monotonic()
        status, body = await self._fetch_alone(tab.ref)
        database = (before, await versions(tab.ref)) if versions is not None else None
        version = _VERSION.search(body) if body is not None else None
        rendered = _RENDERED_AT.search(body) if body is not None else None
        if status != HTTPStatus.OK or version is None or rendered is None:
            return Check(tab.ref, "ended", recorded, None, database)
        fetched = html.unescape(version.group(1).decode())
        if fetched == recorded:
            return Check(tab.ref, "fresh", recorded, fetched, database)
        await asyncio.sleep(wait)
        past = int(rendered.group(1)) + MARGIN_MS
        while tab.last_id is None or int(tab.last_id) <= past:
            if time.monotonic() >= fetched_at + give_up or tab.streams != streams:
                break
            await asyncio.sleep(0.05)
        if tab.streams != streams or not tab.streaming or tab.last_id is None or int(tab.last_id) <= past:
            outcome = "discarded"
        elif tab.shown != recorded:
            outcome = "caught up"
        elif tab.pending or _failing(tab):
            outcome = "refreshing"
        else:
            outcome = "reported"
        return Check(tab.ref, outcome, recorded, fetched, database)

    async def _fetch_alone(self, ref: str) -> tuple[int, bytes | None]:
        """The refresh view's status and, when marked, its body, on a connection of its own:
        verify mode's `fetch()`, outside htmx and the tab's state."""
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            head = f"GET {driver.refresh_path(ref)} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
            writer.write(f"{head}Connection: close\r\n\r\n".encode("latin-1"))
            async with asyncio.timeout(driver.REFRESH_SECONDS):
                status, headers = await driver._head_fields(reader)  # noqa: SLF001
                body = await _read_body(reader, headers)
        except (TimeoutError, OSError, ValueError, IndexError, asyncio.IncompleteReadError):
            return 0, None
        finally:
            writer.close()
        return status, body if headers.get("lf-response") == "1" else None

    async def close(self) -> None:
        """Leaves as closed tabs do: every connection closes."""
        try:
            # Until none is left: a frame read as the tabs close may start a refresh.
            while tasks := list(self._tasks):
                for task in tasks:
                    task.cancel()
                # Waiting passes a cancel of this call on, where awaiting each task would swallow it.
                await asyncio.wait(tasks)
                self._tasks.difference_update(tasks)
                for task in tasks:
                    if not task.cancelled():
                        task.exception()  # retrieved: a task that failed as it closed fails nothing
        finally:
            for stream in self._streams.values():
                stream.writer.close()
            for tab in self.tabs:
                if tab.connection is not None:
                    tab.connection[1].close()
                    tab.connection = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()


def _failing(tab: Tab) -> bool:
    """Its last refresh failed: the client marks the fragment `data-lf-stale` until one succeeds."""
    return bool(tab.refreshes) and (tab.refreshes[-1].error is not None or tab.refreshes[-1].status != HTTPStatus.OK)


async def _read_body(reader: asyncio.StreamReader, headers: dict[str, str]) -> bytes:
    if "content-length" in headers:
        return await reader.readexactly(int(headers["content-length"]))
    if "chunked" in headers.get("transfer-encoding", "").lower():
        body = b""
        while size := int((await reader.readline()).split(b";")[0], 16):
            body += (await reader.readexactly(size + 2))[:-2]
        while (await reader.readline()) not in {b"\r\n", b""}:
            pass
        return body
    return await reader.read()
