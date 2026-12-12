"""The capacity harness's latencies start at the commit and end where the client's would
(tests/capacity/driver.py, docs/spec/acceptance.md#capacity-and-endurance).

A latency measured from after the publish, or viewers that refreshed without the client's
jitter, would pass the latency and fan-out targets with less measured than they name.
"""

from __future__ import annotations

import asyncio
import time
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.test import Client
from django.test import override_settings

from django_live_fragments import backends
from tests.backends import StampingBackend
from tests.capacity import driver
from tests.capacity.driver import Crowd

if TYPE_CHECKING:
    from collections.abc import Iterator

REFS = [f"testapp.note:{n}" for n in range(1, 41)]
UNMARKED = "testapp.plain"
# The client's jitter is 0 to 250 ms; a loaded runner adds to it.
JITTER_AT_MOST = driver.JITTER_SECONDS + 0.15
# 40 draws from 0 to 250 ms spread far wider than this; refreshes sent at once, far less.
SPREAD_AT_LEAST = 0.1


@pytest.fixture
def stamping() -> Iterator[StampingBackend]:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.StampingBackend"}):
        backend = backends.get_backend()
        assert isinstance(backend, StampingBackend)
        yield backend


@pytest.mark.django_db(transaction=True)
def test_the_timed_write_answers_its_commit_from_before_its_publish(stamping: StampingBackend) -> None:
    from tests.project.testapp.models import Note

    note = Note.objects.create(pk=7, title="first")

    response = Client().post(f"/notes/{note.pk}/rename/timed/", {"title": "second"})

    assert response.status_code == HTTPStatus.OK
    assert Note.objects.get(pk=note.pk).title == "second"
    [(topic, published_at)] = stamping.stamped
    assert topic == f"note:{note.pk}"
    assert float(response.content) <= published_at


def test_quantile_is_the_nearest_rank() -> None:
    values = [float(n) for n in range(1, 101)]
    assert driver.quantile(values, 0.5) == 50.0  # noqa: PLR2004
    assert driver.quantile(values, 0.99) == 99.0  # noqa: PLR2004
    assert driver.quantile([3.0], 0.99) == 3.0  # noqa: PLR2004


async def _request(reader: asyncio.StreamReader) -> tuple[str, bytes]:
    """The next request's path and headers; no path once the client has left."""
    line = await reader.readline()
    if not line.strip():
        return "", b""
    head = b""
    while (header := await reader.readline()) not in {b"\r\n", b""}:
        head += header
    return line.split()[1].decode(), head


class FakeWorker:
    """A server for one viewer: its stream sends a `refresh` of `REFS`, then one of
    `UNMARKED`, and every other connection answers refreshes, keeping each open as uvicorn
    does unless a request asks to close it. It notes when each frame was sent, when each
    refresh arrived, and each connection that carried refreshes."""

    def __init__(self) -> None:
        self.sent: list[float] = []
        self.arrived: dict[str, float] = {}
        self.connections: list[str] = []

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        path, head = await _request(reader)
        if path.startswith(driver.STREAM):
            await self._stream(reader, writer)
            return
        self.connections.append(path)
        while path:
            self.arrived[path] = time.monotonic()
            marked = "" if UNMARKED in path else "LF-Response: 1\r\n"
            closing = b"connection: close" in head.lower()
            close = "Connection: close\r\n" if closing else ""
            writer.write(f"HTTP/1.1 200 OK\r\n{marked}{close}Content-Length: 2\r\n\r\nok".encode())
            await writer.drain()
            path, head = ("", b"") if closing else await _request(reader)
        writer.close()

    async def _stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
        writer.write(b"id: 1\nevent: heartbeat\ndata:\n\n")
        await writer.drain()
        for frame in range(2):
            await asyncio.sleep(0.5)
            refs = REFS if frame == 0 else [UNMARKED]
            data = ", ".join(f'"{ref}"' for ref in refs)
            self.sent.append(time.monotonic())
            writer.write(f"id: {frame + 2}\nevent: refresh\ndata: [{data}]\n\n".encode())
            await writer.drain()
        await reader.read()  # until the viewer leaves
        writer.close()


def test_a_viewer_refreshes_each_listed_ref_after_the_clients_jitter() -> None:
    fake = FakeWorker()

    async def scenario() -> list[driver.Refreshed]:
        server = await asyncio.start_server(fake.serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server, Crowd(f"http://127.0.0.1:{port}", viewers=True) as crowd:
            await crowd.open([driver.stream_path(["testapp.note:1"])], concurrency=1)
            while len(crowd.refreshed) < len(REFS) + 1:  # noqa: ASYNC110 (the driver has no event for it)
                await asyncio.sleep(0.05)
            return list(crowd.refreshed)

    refreshed = asyncio.run(asyncio.wait_for(scenario(), timeout=10))

    by_ref = {one.ref: one for one in refreshed}
    assert sorted(by_ref) == sorted([*REFS, UNMARKED])
    assert {by_ref[ref].trigger for ref in REFS} == {0}
    assert by_ref[UNMARKED].trigger == 1
    assert all(one.status == HTTPStatus.OK and one.ended_at is not None for one in refreshed)
    assert all(by_ref[ref].marked for ref in REFS)
    assert not by_ref[UNMARKED].marked
    assert len(fake.connections) == 1, "a viewer sends its refreshes on one connection it keeps"
    waits = [fake.arrived[driver.refresh_path(ref)] - fake.sent[0] for ref in REFS]
    assert min(waits) >= 0
    assert max(waits) < JITTER_AT_MOST
    assert max(waits) - min(waits) > SPREAD_AT_LEAST
