"""1,000 idle streams on one worker: their memory, threads, CPU, bus and database connections.

docs/spec/acceptance.md#capacity-and-endurance gives the targets, which this test asserts
once it has recorded every measure: a target that fails still leaves the others' numbers.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from django_live_fragments import conf
from tests.capacity import driver
from tests.capacity import process
from tests.capacity.driver import Crowd

if TYPE_CHECKING:
    from tests.capacity.measures import BusClients
    from tests.capacity.measures import DatabaseConnections
    from tests.capacity.results import Results
    from tests.workers import Worker

SCENARIO = "1,000 idle streams on one worker"
STREAMS = 1000
# Streams connecting at once. A connect to a topic not yet subscribed waits for the bus to
# confirm its SUBSCRIBE, one at a time per listener, so its reads hardly overlap; connects to
# a subscribed topic read at once, and a command pool that grew with the streams would open
# about this many connections, far past `COMMAND_CONNECTIONS_AT_MOST`.
CONCURRENCY = 100
COMMAND_CONNECTIONS_AT_MOST = CONCURRENCY // 4
# Long enough for every read of a burst of connects to have reached the bus.
BURST_SECONDS = 0.5
# At rest, each stream gets one heartbeat in this window, and the listener its pings.
REST_SECONDS = conf.Settings.HEARTBEAT_SECONDS + 5
MEMORY_PER_STREAM_AT_MOST = 50 * 1024
CPU_AT_REST_AT_MOST = 0.05
# A thread the worker starts once, such as one of the executor's, while the streams connect.
THREADS_BEYOND_THE_STREAMS = 5


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.timeout(600)
def test_a_thousand_idle_streams_on_one_worker(
    capacity_worker: Worker, bus_clients: BusClients, database_connections: DatabaseConnections, results: Results
) -> None:
    worker = capacity_worker
    assert worker.process is not None
    pid = worker.process.pid
    refs = [f"testapp.note:{pk}" for pk in driver.create_notes(worker, STREAMS)]
    paths = [driver.stream_path([ref]) for ref in refs]

    async def scenario() -> None:
        # The listener, its connections and the database's are made by the first stream:
        # the baseline is taken once one has come and gone, and its thread has ended.
        async with Crowd(worker.url) as first:
            await first.open(paths[:1], concurrency=1)
        await asyncio.sleep(1)
        before = await asyncio.to_thread(process.sample, pid)
        held_before = database_connections.count()
        async with Crowd(worker.url) as crowd:
            await crowd.open(paths, concurrency=CONCURRENCY)
            assert len(crowd.clients) == STREAMS
            await asyncio.sleep(1)
            idle = await asyncio.to_thread(process.sample, pid)
            await asyncio.sleep(REST_SECONDS)
            rested = await asyncio.to_thread(process.sample, pid)
            subscriptions = bus_clients.subscription_connections()
            commands = bus_clients.command_connections()
            held = database_connections.count() - held_before
            assert crowd.ended() == [], "a stream ended while idle"
            # A burst on the first stream's topic, subscribed already: nothing spaces its reads.
            await crowd.open([driver.stream_path([refs[0]])] * CONCURRENCY, concurrency=CONCURRENCY)
            await asyncio.sleep(BURST_SECONDS)
            commands_in_a_burst = bus_clients.command_connections()

        memory = (idle.rss - before.rss) / STREAMS
        threads = idle.threads - before.threads
        cpu = process.cpu_share(idle, rested)
        record = results.recorder(SCENARIO)
        record("memory per stream", memory / 1024, "KB", f"< {MEMORY_PER_STREAM_AT_MOST // 1024}")
        record("threads added", threads, "", f"<= {STREAMS} (one per stream)")
        record("file descriptors added", idle.fds - before.fds, "", None)
        record("CPU at rest", cpu * 100, "% of a core", f"< {CPU_AT_REST_AT_MOST * 100:g}")
        record("subscription connections", subscriptions, "", "1")
        record("command connections", commands, "", f"<= {COMMAND_CONNECTIONS_AT_MOST}")
        record(
            f"command connections, {CONCURRENCY} connecting at once",
            commands_in_a_burst,
            "",
            f"<= {COMMAND_CONNECTIONS_AT_MOST}",
        )
        record("database connections held", held, "", "0")
        record("connect p50", crowd.connect_seconds(0.5) * 1000, "ms", None)
        record("connect p99", crowd.connect_seconds(0.99) * 1000, "ms", None)

        assert memory < MEMORY_PER_STREAM_AT_MOST
        assert threads <= STREAMS + THREADS_BEYOND_THE_STREAMS
        assert cpu < CPU_AT_REST_AT_MOST
        assert subscriptions == 1
        assert commands <= COMMAND_CONNECTIONS_AT_MOST
        assert commands_in_a_burst <= COMMAND_CONNECTIONS_AT_MOST
        assert held == 0

    asyncio.run(scenario())
