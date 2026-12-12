"""Fan-out: one shared topic, 500 viewers, one write per second, 60 s.

docs/spec/acceptance.md#capacity-and-endurance: "latency p99 < 1 s; database pool never
exhausted; no errors". The viewers are the load driver's, each refreshing as the client
does (`tests/capacity/driver.py`): a browser page each would not fit a runner, and the
server's work is the same 500 refreshes per write. A latency runs from the write's commit,
which the write's view answers, to the last byte of a viewer's refresh.

The worker reads the database through Django's connection pool (`pooled_worker`): without
one, each of the 500 refreshes' threads opens a connection of its own, and PostgreSQL
refuses those past its limit. The pool is exhausted when a request fails for want of a
connection, which psycopg's pool counts in `requests_errors`; a wait for one is part of
the latency.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from tests.capacity import driver
from tests.capacity import process
from tests.capacity.driver import Crowd
from tests.capacity.driver import quantile
from tests.workers import create_note

if TYPE_CHECKING:
    from tests.capacity.measures import DatabaseConnections
    from tests.capacity.results import Results
    from tests.workers import Worker

SCENARIO = "Fan-out: one shared topic, 500 viewers, one write per second, 60 s"
VIEWERS = 500
WRITES = 60
WRITE_EVERY_SECONDS = 1.0
CONCURRENCY = 100
P99_AT_MOST_MS = 1000
# The writes keep to their schedule: the last commits at most this share of the run late.
SCHEDULE_SLACK = 0.02
# What a worker logs for a failed request or a failed publish.
ERRORS = ("ERROR", "Traceback")


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.timeout(400)
def test_fan_out_to_five_hundred_viewers(
    pooled_worker: Worker, database_connections: DatabaseConnections, results: Results
) -> None:
    worker = pooled_worker
    assert worker.process is not None
    pid = worker.process.pid
    pk = create_note(worker)
    ref = f"testapp.note:{pk}"

    async def scenario() -> None:
        commits: list[float] = []
        async with Crowd(worker.url, viewers=True) as crowd:
            await crowd.open([driver.stream_path([ref])] * VIEWERS, concurrency=CONCURRENCY)
            assert len(crowd.clients) == VIEWERS
            before = await asyncio.to_thread(process.sample, pid)
            with database_connections.peak() as peak:
                started = time.monotonic()
                for index in range(WRITES):
                    await asyncio.sleep(max(0.0, started + index * WRITE_EVERY_SECONDS - time.monotonic()))
                    commits.append(await asyncio.to_thread(driver.rename_timed, worker, pk, uuid.uuid4().hex))
                await crowd.settle()
            after = await asyncio.to_thread(process.sample, pid)
            pool = await asyncio.to_thread(pool_stats, worker)
            ended = crowd.ended()
            frames = [sum(1 for frame in client.frames if frame.event == "refresh") for client in crowd.clients]
            refreshed = list(crowd.refreshed)

        failed = [one for one in refreshed if one.status != HTTPStatus.OK or not one.marked or one.ended_at is None]
        latencies = [
            one.ended_at - commits[one.trigger]
            for one in refreshed
            if one.ended_at is not None and one.trigger < len(commits)
        ]
        logged = [line for line in worker.logged if any(error in line for error in ERRORS)]
        p99 = quantile(latencies, 0.99)
        span = (commits[-1] - commits[0]) / 1000
        scheduled = (WRITES - 1) * WRITE_EVERY_SECONDS
        met = {
            "rate": span <= scheduled * (1 + SCHEDULE_SLACK),
            "p99": p99 < P99_AT_MOST_MS,
            "pool": pool.get("requests_errors", 0) == 0,
            "refreshes": failed == [] and len(refreshed) == VIEWERS * WRITES,
            "streams": ended == [] and set(frames) == {WRITES},
            "logged": logged == [],
        }
        record = results.recorder(SCENARIO)
        rate_target = f">= {1 / (WRITE_EVERY_SECONDS * (1 + SCHEDULE_SLACK)):.2f}"
        record("writes per second", (WRITES - 1) / span, "", rate_target, met=met["rate"])
        record("refreshes", len(refreshed), "", f"{VIEWERS * WRITES}, each a marked 200", met=met["refreshes"])
        record("latency p50", quantile(latencies, 0.5), "ms")
        record("latency p99", p99, "ms", f"< {P99_AT_MOST_MS}", met=met["p99"])
        record("latency max", max(latencies), "ms")
        record("database connections, peak", peak.value, "", f"recorded; the pool holds {pool['max_size']}")
        record("requests that got no connection", pool.get("requests_errors", 0), "", "0", met=met["pool"])
        record("requests that waited for a connection", pool.get("requests_queued", 0), "")
        record(
            "streams ended or missing a refresh",
            VIEWERS - frames.count(WRITES) + len(ended),
            "",
            "0",
            met=met["streams"],
        )
        record("error lines logged", len(logged), "", "0", met=met["logged"])
        record("worker CPU", (after.cpu - before.cpu) / (after.at - before.at) * 100, "% of a core")

        assert peak.readings > WRITES, "the database's connections were hardly read"
        assert min(latencies) > 0, f"a refresh ended before its write's commit: {min(latencies):.1f} ms"
        unmet = [name for name, held in met.items() if not held]
        assert unmet == [], (
            f"targets not met: {unmet}; see the capacity table; {[one.error for one in failed[:3]]} {logged[:3]}"
        )

    driver.run(scenario())


def pool_stats(worker: Worker) -> dict[str, int]:
    """The counters of the worker's connection pool, since it started."""
    status, body = worker.get("/harness/pool/")
    assert status == HTTPStatus.OK, body
    stats: dict[str, int] = json.loads(body)
    return stats
