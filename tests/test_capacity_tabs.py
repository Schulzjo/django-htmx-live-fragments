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

from tests.capacity import tabs
from tests.capacity.driver import STREAM
from tests.capacity.tabs import Tabs

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

    import pytest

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
    """A server for tabs: each refresh answers the note's `version`, marked, kept alive
    unless `close_after_render`; each stream runs the next of `streams`."""

    streams: list[Callable[[Fake, Connect, asyncio.StreamWriter], Awaitable[None]]]
    version: str = "v1"
    close_after_render: bool = False
    connects: list[Connect] = field(default_factory=list)
    refreshes: list[float] = field(default_factory=list)

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        path, headers = await _request(reader)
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
                f'<div data-lf-fragment="testapp.note" data-lf-key="1" data-lf-at="{RENDERED_AT}" '
                f'data-lf-version="{self.version}">note</div>'
            ).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nLF-Response: 1\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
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
