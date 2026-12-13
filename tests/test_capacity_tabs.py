"""The capacity harness's tabs act as the client does (tests/capacity/tabs.py).

The outage, restart and rotation rows (docs/spec/acceptance.md#capacity-and-endurance)
judge the server by what 1,000 such tabs do. A tab that reconnected at once instead of
after its stream's `retry:`, or that handed over without waiting for the new stream,
would pass those rows with less measured than they name. Each test serves a tab from a
fake server on this machine.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import random
import time
from dataclasses import dataclass
from dataclasses import field
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.capacity import tabs
from tests.capacity.driver import STREAM
from tests.capacity.tabs import Tabs

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

REF = "testapp.note:1"
RENDERED_AT = 1000
# A tab acts within this of when it should, on a loaded runner.
LATE_AT_MOST = 0.4
SECONDS = 20
# A tab closes at once; one that swallowed its cancel would never. Timed, not only waited
# for: a cancel swallowed on the way also swallows `wait_for`'s own.
CLOSE_SECONDS = 3
# The `retry:` of the stream that drops, in seconds.
RETRY = 0.7
# client.js's first reopen of a refused stream comes after a random 1 to 10 s, doubled per
# consecutive refusal up to 60 s (`REOPEN_FIRST`, `REOPEN_CAP`).
REOPEN_FIRST = 1.0
REOPEN_FIRST_AT_MOST = 10.0
REOPEN_CAP = 60.0


@dataclass
class Connect:
    """One stream request the fake got: its path, its `Last-Event-ID` if any, when it
    arrived, when its first frame was sent, and when the tab closed it."""

    path: str
    last_event_id: str | None
    arrived: float
    first_frame: float | None = None
    closed: float | None = None


@dataclass
class Fake:
    """A server for tabs: each refresh answers the note's `version` rendered at
    `rendered_at`, with `status`, marked unless `unmarked`, kept alive unless
    `close_after_render`; each stream runs the next of `streams`. `connections` counts the
    connections that weren't a stream's."""

    streams: list[Callable[[Fake, Connect, asyncio.StreamWriter], Awaitable[None]]]
    version: str = "v1"
    rendered_at: int = RENDERED_AT
    status: int = HTTPStatus.OK
    unmarked: bool = False
    close_after_render: bool = False
    connects: list[Connect] = field(default_factory=list)
    refreshes: list[float] = field(default_factory=list)
    connections: int = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        path, headers = await _request(reader)
        if path and not path.startswith(STREAM):
            self.connections += 1
        if path.startswith(STREAM):
            connect = Connect(path, headers.get("last-event-id"), time.monotonic())
            self.connects.append(connect)
            # Until the tab closes it: writing to a tab that closed fails, and a close with
            # frames unread resets the connection.
            with contextlib.suppress(ConnectionError):
                await self.streams[len(self.connects) - 1](self, connect, writer)
                await reader.read()
            connect.closed = time.monotonic()
            writer.close()
            return
        while path:
            self.refreshes.append(time.monotonic())
            body = (
                f'<div data-lf-fragment="testapp.note" data-lf-key="1" data-lf-at="{self.rendered_at}" '
                f'data-lf-version="{self.version}">note</div>'
            ).encode()
            marked = b"" if self.unmarked else b"LF-Response: 1\r\n"
            head = b"HTTP/1.1 %d %s\r\n%sContent-Length: %d\r\n\r\n" % (
                self.status,
                HTTPStatus(self.status).phrase.encode(),
                marked,
                len(body),
            )
            writer.write(head + body)
            await writer.drain()
            if self.close_after_render:
                self.close_after_render = False
                break
            path, headers = await _request(reader)
        writer.close()


async def _request(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    """The next request's path and headers by lower-case name; no path once the client has left."""
    line = await reader.readline()
    if not line.strip():
        return "", {}
    headers = {}
    while (header := await reader.readline()) not in {b"\r\n", b""}:
        name, _, value = header.decode().partition(":")
        headers[name.strip().lower()] = value.strip()
    return line.split()[1].decode(), headers


def _frame(connect: Connect, writer: asyncio.StreamWriter, text: str) -> None:
    if connect.first_frame is None:
        connect.first_frame = time.monotonic()
    writer.write(text.encode())


async def _head(writer: asyncio.StreamWriter) -> None:
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
    await writer.drain()


def _serve(fake: Fake, scenario: Callable[[str], Awaitable[None]]) -> None:
    async def run() -> None:
        server = await asyncio.start_server(fake.serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            await scenario(f"http://127.0.0.1:{port}")

    asyncio.run(asyncio.wait_for(run(), timeout=SECONDS))


def test_a_tab_streams_from_its_render_and_retries_after_retry_with_last_event_id() -> None:
    async def dropped(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: {RETRY * 1000:.0f}\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        _frame(connect, writer, "id: 1500\nevent: heartbeat\ndata:\n\n")
        await writer.drain()
        await asyncio.sleep(0.2)
        connect.closed = time.monotonic()
        writer.close()

    async def kept(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, "retry: 3000\nid: 1500\nevent: heartbeat\ndata:\n\n")
        await writer.drain()

    fake = Fake([dropped, kept])
    shown: list[tabs.Tab] = []

    async def scenario(url: str) -> None:
        async with Tabs(url) as crowd:
            await crowd.open([REF], concurrency=1)
            while len(fake.connects) < len(fake.streams) or fake.connects[-1].first_frame is None:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
            shown.extend(crowd.tabs)

    _serve(fake, scenario)

    first, second = fake.connects
    assert f"since={RENDERED_AT}" in first.path, "a tab streams from its render's data-lf-at"
    assert first.last_event_id is None
    assert second.path == first.path, "EventSource retries the same URL"
    assert second.last_event_id == "1500"
    assert first.closed is not None
    waited = second.arrived - first.closed
    assert RETRY <= waited < RETRY + LATE_AT_MOST, f"retried after {waited:.2f} s, not its retry: of {RETRY} s"
    (tab,) = shown
    assert tab.shown == "v1"
    assert [(one.retry, one.opened_at is not None) for one in tab.reconnects] == [(RETRY, True)]
    assert tab.retry == 3.0  # noqa: PLR2004


def test_a_tab_hands_over_on_rotate_reading_the_old_stream_until_the_new_one_opens() -> None:
    async def rotating(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: 5000\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        _frame(connect, writer, "id: 2000\nevent: rotate\ndata:\n\n")
        await writer.drain()
        await asyncio.sleep(0.2)
        fake.version = "v2"
        _frame(connect, writer, f'id: 2100\nevent: refresh\ndata: ["{REF}"]\n\n')
        await writer.drain()

    async def slow_to_open(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        await asyncio.sleep(0.8)
        _frame(connect, writer, "retry: 5000\nid: 2000\nevent: heartbeat\ndata:\n\n")
        await writer.drain()

    fake = Fake([rotating, slow_to_open])
    shown: list[tabs.Tab] = []

    async def scenario(url: str) -> None:
        async with Tabs(url) as crowd:
            await crowd.open([REF], concurrency=1)
            while fake.connects[0].closed is None:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)
            shown.extend(crowd.tabs)

    _serve(fake, scenario)

    old, new = fake.connects
    assert "since=2000" in new.path, "the handover resumes from the old stream's last id"
    assert new.last_event_id is None, "the handover opens a new stream, not EventSource's retry"
    assert old.closed is not None
    assert new.first_frame is not None
    assert old.closed >= new.first_frame, "the old stream closed before the new one was open"
    (tab,) = shown
    assert tab.rotations == 1
    assert tab.shown == "v2", "a refresh on the old stream during the handover was not read"
    assert tab.reconnects == []


def test_a_tab_spreads_its_refresh_after_refresh_all_over_five_seconds() -> None:
    count = 20

    def refresh_all() -> Callable[[Fake, Connect, asyncio.StreamWriter], Awaitable[None]]:
        async def stream(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
            await _head(writer)
            _frame(connect, writer, f"retry: 5000\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
            await writer.drain()
            await asyncio.sleep(0.3)
            fake.version = "v2"
            sent.append(time.monotonic())
            writer.write(b"id: 3000\nevent: refresh-all\ndata:\n\n")
            await writer.drain()

        return stream

    sent: list[float] = []
    fake = Fake([refresh_all() for _ in range(count)])
    shown: list[tabs.Tab] = []

    async def scenario(url: str) -> None:
        async with Tabs(url) as crowd:
            await crowd.open([REF] * count, concurrency=count)
            renders = len(fake.refreshes)
            while len(fake.refreshes) < renders + count:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            shown.extend(crowd.tabs)

    _serve(fake, scenario)

    waits = sorted(arrived - min(sent) for arrived in fake.refreshes[count:])
    assert len(waits) == count
    assert waits[0] >= 0
    assert waits[-1] < tabs.SPREAD_SECONDS + LATE_AT_MOST
    assert waits[-1] - waits[0] > 1, "refreshes after refresh-all came at once, not spread over 0-5 s"
    assert all(tab.shown == "v2" for tab in shown)
    assert all(len(tab.refresh_alls) == 1 for tab in shown)
    assert all([one.cause for one in tab.refreshes] == ["refresh-all"] for tab in shown)
    assert all(one.status == HTTPStatus.OK and one.error is None for tab in shown for one in tab.refreshes)


def test_a_tab_refreshes_on_a_new_connection_once_its_kept_one_is_closed() -> None:
    async def refreshing(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: 5000\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        await writer.drain()
        await asyncio.sleep(0.3)
        fake.version = "v2"
        writer.write(f'id: 3000\nevent: refresh\ndata: ["{REF}"]\n\n'.encode())
        await writer.drain()

    fake = Fake([refreshing], close_after_render=True)
    shown: list[tabs.Tab] = []

    async def scenario(url: str) -> None:
        async with Tabs(url) as crowd:
            await crowd.open([REF], concurrency=1)
            while len(fake.refreshes) < 2:  # noqa: ASYNC110, PLR2004
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
            shown.extend(crowd.tabs)

    _serve(fake, scenario)

    (tab,) = shown
    assert [(one.cause, one.status, one.error) for one in tab.refreshes] == [("refresh", HTTPStatus.OK, None)]
    assert tab.shown == "v2"
    assert tab.changed_at is not None


Point = tuple[tuple[str, int], ...]
# Turns of the event loop a handover takes at the most, its new stream answering in 50 ms.
HANDOVER_TURNS = 500_000


def _handing_over(crowd: Tabs) -> Point | None:
    """Where the tab's task waits, as its chain of coroutines (name, line), while it is in
    `_hand_over`; none otherwise."""
    for task in crowd._tasks:  # noqa: SLF001
        chain = []
        coroutine: Any = task.get_coro()
        while coroutine is not None and getattr(coroutine, "cr_frame", None) is not None:
            chain.append((coroutine.cr_code.co_name, coroutine.cr_frame.f_lineno))
            coroutine = coroutine.cr_await
        if any(name == "_hand_over" for name, _ in chain):
            return tuple(chain)
    return None


def _close_during_a_handover(at: Point | None) -> tuple[list[Point], bool, bool]:
    """Runs a handover, closing the tab the first time it waits at `at`: the points it waited
    at until then, whether it closed within `CLOSE_SECONDS`, and whether every stream closed."""

    async def rotating(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: 5000\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        _frame(connect, writer, "id: 2000\nevent: rotate\ndata:\n\n")
        await writer.drain()

    async def opening(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        await asyncio.sleep(0.05)
        _frame(connect, writer, "retry: 5000\nid: 2000\nevent: heartbeat\ndata:\n\n")
        await writer.drain()

    fake = Fake([rotating, opening])
    points: list[Point] = []
    closed_in_time: list[bool] = []

    async def scenario(url: str) -> None:
        crowd = Tabs(url)
        await crowd.open([REF], concurrency=1)
        (tab,) = crowd.tabs
        for _ in range(HANDOVER_TURNS):
            await asyncio.sleep(0)
            point = _handing_over(crowd)
            if point is not None and point not in points:
                points.append(point)
            if point == at or (at is None and tab.rotations):
                break
        started = time.monotonic()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(crowd.close(), timeout=CLOSE_SECONDS)
        closed_in_time.append(time.monotonic() - started < CLOSE_SECONDS / 2)
        await asyncio.sleep(0.5)  # a new stream opening after the tab closed would open by now
        gc.collect()

    _serve(fake, scenario)
    return points, closed_in_time == [True], all(connect.closed is not None for connect in fake.connects)


def test_a_tab_closed_at_any_point_of_a_handover_closes_at_once_and_leaves_no_stream_open() -> None:
    points, _, _ = _close_during_a_handover(None)
    assert len(points) >= 2, f"the handover waited at {points} only"  # noqa: PLR2004

    failed = []
    for point in points:
        reached, in_time, all_closed = _close_during_a_handover(point)
        if point in reached and not (in_time and all_closed):
            failed.append((point, "close() hung" if not in_time else "a stream outlived its tab"))
    assert failed == [], failed


def test_a_tab_reopens_a_refused_retry_from_its_last_id_after_the_clients_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(random, "uniform", lambda low, high: low)

    async def dropped(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: 200\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        _frame(connect, writer, "id: 1500\nevent: heartbeat\ndata:\n\n")
        await writer.drain()
        connect.closed = time.monotonic()
        writer.close()

    async def refused(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        connect.first_frame = time.monotonic()
        writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()

    async def kept(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, "retry: 3000\nid: 1500\nevent: heartbeat\ndata:\n\n")
        await writer.drain()

    fake = Fake([dropped, refused, kept])
    shown: list[tabs.Tab] = []

    async def scenario(url: str) -> None:
        async with Tabs(url) as crowd:
            await crowd.open([REF], concurrency=1)
            while len(fake.connects) < len(fake.streams) or fake.connects[-1].first_frame is None:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            shown.extend(crowd.tabs)

    _serve(fake, scenario)

    _, retried, reopened = fake.connects
    assert retried.last_event_id == "1500", "EventSource's own retry sends Last-Event-ID"
    assert "since=1500" in reopened.path, "the client reopens a refused stream from its last id"
    assert reopened.last_event_id is None, "the reopen is a new stream, not EventSource's retry"
    assert retried.first_frame is not None
    waited = reopened.arrived - retried.first_frame
    assert REOPEN_FIRST <= waited < REOPEN_FIRST + LATE_AT_MOST, f"reopened {waited:.2f} s after the refusal, not 1 s"
    (tab,) = shown
    assert tab.refused == 1


def test_the_reopen_delay_doubles_per_refusal_up_to_the_clients_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(random, "uniform", lambda low, high: low)
    assert [tabs.reopen_delay(n) for n in range(7)] == [1, 2, 4, 8, 16, 32, REOPEN_CAP]
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    assert [tabs.reopen_delay(n) for n in range(4)] == [REOPEN_FIRST_AT_MOST, 20, 40, REOPEN_CAP]


async def _dropping(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
    """A stream that sends `retry: 200` and its id 1500, then ends."""
    await _head(writer)
    _frame(connect, writer, f"retry: 200\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
    _frame(connect, writer, "id: 1500\nevent: heartbeat\ndata:\n\n")
    await writer.drain()
    connect.closed = time.monotonic()
    writer.close()


async def _refusing(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
    connect.first_frame = time.monotonic()
    writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
    await writer.drain()


async def _unanswered(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
    """A connection closed before any response: a failed connection, not a refusal."""
    connect.first_frame = time.monotonic()
    writer.close()


async def _kept(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
    await _head(writer)
    _frame(connect, writer, "retry: 3000\nid: 1500\nevent: heartbeat\ndata:\n\n")
    await writer.drain()


def _run_until_every_stream(fake: Fake, *, rotate_first: bool = False) -> list[tabs.Tab]:
    shown: list[tabs.Tab] = []

    async def scenario(url: str) -> None:
        async with Tabs(url) as crowd:
            await crowd.open([REF], concurrency=1)
            while len(fake.connects) < len(fake.streams) or fake.connects[-1].first_frame is None:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.1)
            shown.extend(crowd.tabs)

    _serve(fake, scenario)
    return shown


def test_consecutive_refusals_double_the_wait_before_each_reopen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(random, "uniform", lambda low, high: low)
    fake = Fake([_dropping, _refusing, _refusing, _kept])

    (tab,) = _run_until_every_stream(fake)

    _, first_refusal, second_refusal, reopened = fake.connects
    assert first_refusal.first_frame is not None
    assert second_refusal.first_frame is not None
    waits = [second_refusal.arrived - first_refusal.first_frame, reopened.arrived - second_refusal.first_frame]
    assert REOPEN_FIRST <= waits[0] < REOPEN_FIRST + LATE_AT_MOST
    assert 2 * REOPEN_FIRST <= waits[1] < 2 * REOPEN_FIRST + LATE_AT_MOST, f"waits {waits}: not doubled"
    assert all("since=1500" in one.path and one.last_event_id is None for one in (second_refusal, reopened))
    assert tab.refused == 2  # noqa: PLR2004


def test_a_failed_connection_after_a_refusal_is_retried_after_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(random, "uniform", lambda low, high: low)
    fake = Fake([_dropping, _refusing, _unanswered, _kept])

    _run_until_every_stream(fake)

    _, _, failed, retried = fake.connects
    assert failed.first_frame is not None
    waited = retried.arrived - failed.first_frame
    assert waited < REOPEN_FIRST, f"retried {waited:.2f} s after a failed connection, not after retry: (0.2 s)"
    assert retried.path == failed.path, "EventSource retries the reopened stream's URL"


def test_a_refused_handover_closes_the_old_stream_and_reopens_after_the_clients_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(random, "uniform", lambda low, high: low)

    async def rotating(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: 200\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        _frame(connect, writer, "id: 2000\nevent: rotate\ndata:\n\n")
        await writer.drain()

    fake = Fake([rotating, _refusing, _kept])

    (tab,) = _run_until_every_stream(fake)

    old, refused, reopened = fake.connects
    assert old.closed is not None
    assert refused.first_frame is not None
    assert old.closed - refused.first_frame < REOPEN_FIRST, "the old stream stayed open after a refused handover"
    waited = reopened.arrived - refused.first_frame
    assert REOPEN_FIRST <= waited < REOPEN_FIRST + LATE_AT_MOST, f"reopened {waited:.2f} s after, not 1 s"
    assert "since=2000" in reopened.path
    assert reopened.last_event_id is None
    assert tab.rotations == 0


def test_a_refresh_the_old_stream_brings_as_the_tab_closes_is_closed_with_it() -> None:
    """The tab closes in the turn a `refresh` reaches its old stream during a handover: the
    refresh that frame starts is cancelled with the tab, and no connection stays open."""
    old_writer: list[asyncio.StreamWriter] = []

    async def rotating(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: 5000\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        _frame(connect, writer, "id: 2000\nevent: rotate\ndata:\n\n")
        await writer.drain()
        old_writer.append(writer)

    async def never_opens(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)

    fake = Fake([rotating, never_opens])
    after: dict[str, object] = {}

    async def scenario(url: str) -> None:
        crowd = Tabs(url)
        await crowd.open([REF], concurrency=1)
        (tab,) = crowd.tabs
        while len(fake.connects) < len(fake.streams) or not old_writer:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)  # the tab waits for the new stream's first frame
        buffer = crowd._streams[id(tab)].writer._reader._buffer  # type: ignore[attr-defined]  # noqa: SLF001
        old_writer[0].write(f'id: 3000\nevent: refresh\ndata: ["{REF}"]\n\n'.encode())
        for _ in range(HANDOVER_TURNS):
            if buffer:
                break
            await asyncio.sleep(0)
        refreshes = len(fake.refreshes)
        await crowd.close()
        after["tasks"] = len(crowd._tasks)  # noqa: SLF001
        await asyncio.sleep(0.5)  # a refresh that outlived the tab would have been sent by now
        after["refreshes"] = len(fake.refreshes) - refreshes
        after["connection"] = tab.connection is not None and not tab.connection[1].is_closing()

    _serve(fake, scenario)

    assert after == {"tasks": 0, "refreshes": 0, "connection": False}


# The verify check (docs/spec/client.md#verify-mode), which the soak row runs on each tab.
# The fetched render's `data-lf-at`: an id more than `CATCH_UP_MARGIN` (5 s) past it ends the wait.
FETCHED_AT = 5000
AT_THE_MARGIN = FETCHED_AT + 5000
PAST_THE_MARGIN = AT_THE_MARGIN + 1
WAIT = 0.3
LONG_WAIT = 1.0
GIVE_UP = 3.0


class Outbox:
    """Frames for the fake's controlled streams to send, a queue per stream in the order they
    opened; an empty text ends that stream."""

    def __init__(self) -> None:
        self.queues: list[asyncio.Queue[str]] = []

    def send(self, text: str, stream: int = -1) -> None:
        self.queues[stream].put_nowait(text)


def _controlled(
    outbox: Outbox, retry_ms: int = 5000
) -> Callable[[Fake, Connect, asyncio.StreamWriter], Awaitable[None]]:
    async def stream(fake: Fake, connect: Connect, writer: asyncio.StreamWriter) -> None:
        await _head(writer)
        _frame(connect, writer, f"retry: {retry_ms}\nid: {RENDERED_AT}\nevent: heartbeat\ndata:\n\n")
        await writer.drain()
        queue: asyncio.Queue[str] = asyncio.Queue()
        outbox.queues.append(queue)
        while text := await queue.get():
            _frame(connect, writer, text)
            await writer.drain()
        connect.closed = time.monotonic()
        writer.close()

    return stream


def _heartbeat(at: int) -> str:
    return f"id: {at}\nevent: heartbeat\ndata:\n\n"


async def _until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + SECONDS / 2
    while not condition():
        assert time.monotonic() < deadline, "the fake never got there"
        await asyncio.sleep(0.01)


def _check(  # noqa: PLR0913
    fake: Fake,
    outbox: Outbox,
    during: Callable[[Tabs, tabs.Tab], Awaitable[None]],
    *,
    wait: float = WAIT,
    give_up: float = GIVE_UP,
    versions: Callable[[str], Awaitable[str | None]] | None = None,
    before: Callable[[tabs.Tab], Awaitable[None]] | None = None,
    stale: bool = False,
) -> dict[str, Any]:
    """Opens a tab on `fake`, makes the fake render `v2` at `FETCHED_AT` if `stale`, runs
    `before` on the tab, then a check of it with `during` beside the check once its fetch has
    arrived: the check, its length, the tab, its kept connection before and after the check,
    and the fetches it made."""
    found: dict[str, Any] = {}

    async def scenario(url: str) -> None:
        try:
            async with Tabs(url) as crowd:
                await crowd.open([REF], concurrency=1)
                (tab,) = crowd.tabs
                await _until(lambda: outbox.queues)
                if stale:
                    fake.version, fake.rendered_at = "v2", FETCHED_AT
                if before is not None:
                    await before(tab)
                found["kept"] = tab.connection
                connections = fake.connections
                started = time.monotonic()
                checking = asyncio.ensure_future(crowd.verify(tab, wait=wait, give_up=give_up, versions=versions))
                await _until(lambda: fake.connections > connections or checking.done())
                await during(crowd, tab)
                found["check"] = await checking
                found["seconds"] = time.monotonic() - started
                found["fetches"] = fake.connections - connections
                found["tab"] = tab
                found["kept after"] = tab.connection
        finally:
            # The fake's streams end too, so that its server can close.
            for queue in outbox.queues:
                queue.put_nowait("")

    _serve(fake, scenario)
    return found


async def _nothing(crowd: Tabs, tab: tabs.Tab) -> None:
    pass


def test_a_check_finds_a_tab_showing_the_fetched_version_fresh_and_leaves_the_tab_alone() -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    found = _check(fake, outbox, _nothing)

    check = found["check"]
    assert (check.ref, check.outcome, check.recorded, check.fetched) == (REF, "fresh", "v1", "v1")
    assert found["fetches"] == 1, "a check fetches on a connection of its own"
    assert found["kept"] is not None
    assert found["kept after"] is found["kept"], "a check used the tab's kept connection"
    assert found["tab"].refreshes == [], "a check refreshed the tab"
    assert found["seconds"] < WAIT, "a fresh check waited"


def test_a_tab_still_showing_the_recorded_version_once_an_id_past_the_margin_came_is_reported() -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        outbox.send(_heartbeat(PAST_THE_MARGIN))

    found = _check(fake, outbox, during, stale=True)

    check = found["check"]
    assert (check.outcome, check.recorded, check.fetched) == ("reported", "v1", "v2")
    assert found["tab"].shown == "v1", "a check swapped the fetched version in"


def test_an_id_at_the_margin_past_the_fetched_render_does_not_end_the_wait() -> None:
    """The fetch renders at `FETCHED_AT` while the tab rendered at `RENDERED_AT`: only an id
    more than `CATCH_UP_MARGIN` past the fetched render ends the wait."""
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        outbox.send(_heartbeat(AT_THE_MARGIN))

    found = _check(fake, outbox, during, give_up=1.5, stale=True)

    assert found["tab"].last_id == str(AT_THE_MARGIN)
    assert found["check"].outcome == "discarded", "an id at the margin ended the wait"


def test_the_wait_lasts_t_before_an_id_ends_it() -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        outbox.send(_heartbeat(PAST_THE_MARGIN))

    found = _check(fake, outbox, during, wait=LONG_WAIT, stale=True)

    assert found["check"].outcome == "reported"
    assert LONG_WAIT <= found["seconds"] < LONG_WAIT + LATE_AT_MOST, f"waited {found['seconds']:.2f} s, not T"


def test_a_tab_that_refreshed_during_the_wait_is_not_reported() -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        outbox.send(f'id: 4000\nevent: refresh\ndata: ["{REF}"]\n\n')
        await _until(lambda: tab.shown == "v2")
        outbox.send(_heartbeat(PAST_THE_MARGIN))

    found = _check(fake, outbox, during, stale=True)

    assert (found["check"].outcome, found["tab"].shown) == ("caught up", "v2")


@pytest.mark.parametrize("change", ["drop", "rotate"])
def test_a_check_is_discarded_when_the_stream_changes_during_the_wait(change: str) -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox, retry_ms=100), _controlled(outbox)])

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        outbox.send("" if change == "drop" else "id: 3000\nevent: rotate\ndata:\n\n")
        await _until(lambda: len(outbox.queues) == 2)  # noqa: PLR2004
        outbox.send(_heartbeat(PAST_THE_MARGIN))

    found = _check(fake, outbox, during, stale=True)

    assert found["check"].outcome == "discarded"
    assert (len(found["tab"].reconnects), found["tab"].rotations) == ((1, 0) if change == "drop" else (0, 1))


def test_a_check_is_discarded_when_no_id_past_the_margin_comes_in_time() -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])
    give_up = 1.0

    # The give-up counts from the fetch: counted from the end of the 0.8 s wait, it would end at 1.8 s.
    found = _check(fake, outbox, _nothing, wait=0.8, give_up=give_up, stale=True)

    assert found["check"].outcome == "discarded"
    assert give_up <= found["seconds"] < give_up + LATE_AT_MOST


def test_a_check_waits_on_past_an_id_at_the_margin_for_one_past_it() -> None:
    """The wait itself, not only the outcome: an id at the margin that ended it would leave the
    check to be discarded, where the id past the margin that follows makes it a report."""
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        outbox.send(_heartbeat(AT_THE_MARGIN))
        await asyncio.sleep(WAIT + 0.3)
        outbox.send(_heartbeat(PAST_THE_MARGIN))

    found = _check(fake, outbox, during, give_up=2.0, stale=True)

    assert found["check"].outcome == "reported", "an id at the margin ended the wait"


def test_the_give_up_counts_from_the_fetch_not_from_the_database_read_before_it() -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])
    reads: list[float] = []
    read_seconds = 0.8
    give_up = 1.0

    async def versions(ref: str) -> str | None:
        reads.append(time.monotonic())
        if len(reads) == 1:
            await asyncio.sleep(read_seconds)
        return "v1"

    found = _check(fake, outbox, _nothing, wait=0.1, give_up=give_up, versions=versions, stale=True)

    assert found["check"].outcome == "discarded"
    assert found["seconds"] >= read_seconds + give_up, "the give-up counted from before the fetch"


def test_a_check_is_discarded_when_the_stream_dropped_and_has_not_reopened() -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        outbox.send(_heartbeat(PAST_THE_MARGIN))
        outbox.send("")  # EventSource's retry comes after `retry:`, 5 s

    found = _check(fake, outbox, during, wait=LONG_WAIT, stale=True)

    assert (found["tab"].streams, found["tab"].streaming) == (1, False)
    assert found["check"].outcome == "discarded"


@pytest.mark.parametrize("state", ["refresh in flight", "refresh in its jitter", "refresh-all in its jitter", "failed"])
def test_a_tab_still_showing_the_recorded_version_is_not_reported_while_a_refresh_is_under_way_or_failing(
    state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 5 reports only with no refresh of the ref in flight or pending and no
    `data-lf-stale` mark: a refresh under way or failing is the refresh path's to finish."""
    outbox = Outbox()
    fake = Fake([_controlled(outbox)], close_after_render=state == "refresh in flight")
    jittered = state.endswith("jitter")
    monkeypatch.setattr(random, "uniform", lambda low, high: 2.0 if jittered else low)
    serve = fake.serve
    slow: list[bool] = []

    async def slowed(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if slow:
            await asyncio.sleep(2.0)
        await serve(reader, writer)

    fake.serve = slowed  # type: ignore[method-assign]

    async def during(crowd: Tabs, tab: tabs.Tab) -> None:
        if state == "failed":
            fake.status = HTTPStatus.INTERNAL_SERVER_ERROR
            outbox.send(f'id: 4000\nevent: refresh\ndata: ["{REF}"]\n\n')
            await _until(lambda: tab.refreshes)
            outbox.send(_heartbeat(PAST_THE_MARGIN))
            return
        slow.append(True)
        event = "refresh-all" if state.startswith("refresh-all") else "refresh"
        data = f'["{REF}"]' if event == "refresh" else ""
        outbox.send(f"id: {PAST_THE_MARGIN}\nevent: {event}\ndata: {data}\n\n")

    found = _check(fake, outbox, during, stale=True)

    assert found["tab"].shown == "v1"
    assert found["check"].outcome == "refreshing"


@pytest.mark.parametrize("state", ["refresh pending", "refresh in flight", "refresh failed", "stream ended"])
def test_a_tab_with_a_refresh_pending_or_failed_or_no_open_stream_is_not_picked(
    state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])
    # The jitter before a refresh: long while one is pending, none otherwise.
    monkeypatch.setattr(random, "uniform", lambda low, high: 2.0 if state == "refresh pending" else low)
    serve = fake.serve

    async def slow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if fake.refreshes:  # the render came: a refresh's response takes 2 s
            await asyncio.sleep(2.0)
        await serve(reader, writer)

    if state == "refresh in flight":
        fake.close_after_render = True
        fake.serve = slow  # type: ignore[method-assign]

    async def before(tab: tabs.Tab) -> None:
        if state == "stream ended":
            outbox.send("")
            await _until(lambda: fake.connects[0].closed)
            await asyncio.sleep(0.2)
            return
        if state == "refresh failed":
            fake.status = HTTPStatus.INTERNAL_SERVER_ERROR
        refreshes = len(fake.refreshes)
        outbox.send(f'id: 4000\nevent: refresh\ndata: ["{REF}"]\n\n')
        if state == "refresh failed":
            await _until(lambda: len(tab.refreshes) == 1)
        else:
            await asyncio.sleep(0.3)
            assert len(fake.refreshes) == refreshes, "the refresh was meant to be still pending or in flight"

    found = _check(fake, outbox, _nothing, before=before)

    assert found["check"].outcome == "not picked"
    assert found["fetches"] == 0


@pytest.mark.parametrize("answer", ["unmarked 200", "marked 500"])
def test_a_check_that_gets_anything_but_a_marked_200_ends(answer: str) -> None:
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])

    async def before(tab: tabs.Tab) -> None:
        if answer == "unmarked 200":
            fake.unmarked = True
        else:
            fake.status = HTTPStatus.INTERNAL_SERVER_ERROR

    found = _check(fake, outbox, _nothing, before=before)

    assert (found["check"].outcome, found["check"].fetched) == ("ended", None)
    assert found["seconds"] < WAIT


@pytest.mark.parametrize(
    ("answers", "differs"),
    [(["v0", "v0"], True), (["v0", "v1"], False), (["v1", "v1"], False)],
)
def test_a_check_reads_the_database_before_and_after_its_fetch(answers: list[str], differs: bool) -> None:  # noqa: FBT001
    outbox = Outbox()
    fake = Fake([_controlled(outbox)])
    calls: list[tuple[str, int]] = []
    left = list(answers)

    async def versions(ref: str) -> str | None:
        calls.append((ref, fake.connections))
        return left.pop(0)

    found = _check(fake, outbox, _nothing, versions=versions)

    check = found["check"]
    assert check.database == tuple(answers)
    assert check.differs_from_database is differs
    fetches_before = calls[0][1]
    assert calls == [(REF, fetches_before), (REF, fetches_before + 1)], "the database wasn't read around the fetch"


def test_growth_compares_the_median_of_the_last_tenth_with_the_first() -> None:
    from tests.capacity.measures import growth

    # A tenth of 30 is 3; a spike in either tenth moves its mean, not its median.
    values = [100.0, 1000.0, 100.0, *([100.0] * 24), 110.0, 500.0, 110.0]
    assert growth(values) == pytest.approx(0.10)
    assert growth([200.0] * 15 + [100.0] * 15) == pytest.approx(-0.5)
    assert growth([100.0, 150.0]) == pytest.approx(0.5)
    assert growth([100.0] * 27 + [110.0, 110.0, 500.0]) == pytest.approx(0.10)
