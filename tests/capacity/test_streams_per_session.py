"""50 concurrent streams from one session, each with `MAX_REFS` refs: what they cost, recorded.

docs/spec/security.md#a-limit-on-concurrent-streams: the package doesn't limit the number of
streams, and the load test records what 50 from one session cost. No target: the record is
what a decision on a limit in the package would read.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

import pytest

from django_live_fragments import conf
from tests.capacity import driver
from tests.capacity import process
from tests.capacity.driver import Crowd

if TYPE_CHECKING:
    from tests.capacity.results import Results
    from tests.workers import Worker

SCENARIO = "50 concurrent streams from one session"
STREAMS = 50


@pytest.mark.spec("security.md#a-limit-on-concurrent-streams")
@pytest.mark.timeout(300)
def test_fifty_streams_from_one_session(capacity_worker: Worker, results: Results) -> None:
    worker = capacity_worker
    assert worker.process is not None
    pid = worker.process.pid
    cookie = driver.log_in(worker, "capacity")
    rooms = driver.create_rooms(worker, conf.MAX_REFS, member="capacity")
    # Each stream runs `allowed()` for every ref: a member's rooms, one query per ref.
    path = driver.stream_path([f"testapp.room:{pk}" for pk in rooms])

    async def scenario() -> None:
        async with Crowd(worker.url, cookie=cookie) as first:
            await first.open([path], concurrency=1)
        await asyncio.sleep(1)
        before = await asyncio.to_thread(process.sample, pid)
        async with Crowd(worker.url, cookie=cookie) as crowd:
            started = time.monotonic()
            await crowd.open([path] * STREAMS, concurrency=STREAMS)
            elapsed = time.monotonic() - started
            connected = await asyncio.to_thread(process.sample, pid)
            assert len(crowd.clients) == STREAMS
            assert crowd.ended() == []

        record = results.recorder(SCENARIO)
        record("refs per stream", conf.MAX_REFS, "", None)
        record("time until all connected", elapsed * 1000, "ms", None)
        record("connect p50", crowd.connect_seconds(0.5) * 1000, "ms", None)
        record("connect p99", crowd.connect_seconds(0.99) * 1000, "ms", None)
        record("worker CPU while connecting", connected.cpu - before.cpu, "s", None)
        record("memory added", (connected.rss - before.rss) / 1024, "KB", None)
        record("threads added", connected.threads - before.threads, "", None)

    asyncio.run(scenario())
