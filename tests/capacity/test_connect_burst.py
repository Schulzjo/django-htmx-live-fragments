"""500 new topics subscribed at once on one worker, the bus 20 ms away: every connect in time.

docs/spec/acceptance.md#capacity-and-endurance. Measured against the backend through
Toxiproxy, not through requests to a worker, whose own CPU would be measured instead of the
round trip to the bus. Each connect does what the stream view does on the bus: subscribe, then
its two reads (docs/spec/backends.md#what-a-backend-does, "the limits").
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING

import pytest
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import conf
from tests.bus_fixtures import bus_proxy  # noqa: F401
from tests.capacity import driver
from tests.pubsub_backends import FORCED

if TYPE_CHECKING:
    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.capacity.results import Results
    from tests.toxiproxy import Proxy

SCENARIO = "500 new topics subscribed at once on one worker, the bus 20 ms away"
CONNECTS = 500
LATENCY_MS = 20


@pytest.fixture(params=["redis", "valkey"])
def library(request: pytest.FixtureRequest) -> str:
    name: str = request.param
    return name


async def connect(backend: PubSubBackend, topic: str) -> float:
    """The seconds one connect took, under the stream view's `CONNECT_TIMEOUT`."""
    started = time.monotonic()
    async with asyncio.timeout(conf.CONNECT_TIMEOUT):
        subscription = await backend.subscribe([topic])
        await backend.last_published([topic])
        await backend.last_gap()
    elapsed = time.monotonic() - started
    await subscription.close()
    return elapsed


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.timeout(120)
def test_five_hundred_new_topics_at_once_with_the_bus_20_ms_away(
    bus_proxy: Proxy,  # noqa: F811 (the imported fixture, as an argument)
    bus_url: str,
    library: str,
    results: Results,
) -> None:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": bus_proxy.url_for(bus_url)}):
        backend: PubSubBackend = import_string(FORCED[library])()
    outcomes: list[float | BaseException] = []
    elapsed = 0.0

    async def scenario() -> None:
        nonlocal elapsed
        # A worker that already serves a stream: its listener is connected.
        await backend.subscribe([f"burst:{uuid.uuid4().hex}"])
        bus_proxy.latency(LATENCY_MS)
        topics = [f"burst:{uuid.uuid4().hex}" for _ in range(CONNECTS)]
        started = time.monotonic()
        outcomes.extend(await asyncio.gather(*(connect(backend, topic) for topic in topics), return_exceptions=True))
        elapsed = time.monotonic() - started

    driver.run(scenario())

    seconds = sorted(outcome for outcome in outcomes if isinstance(outcome, float))
    failed = len(outcomes) - len(seconds)
    record = results.recorder(f"{SCENARIO} ({library})")
    record("connects", CONNECTS, "")
    record("round trip added", LATENCY_MS, "ms")
    record("refused (past CONNECT_TIMEOUT)", failed, "", "0", met=failed == 0)
    record("time until all connected", elapsed * 1000, "ms")
    if seconds:
        record("connect p50", seconds[len(seconds) // 2] * 1000, "ms")
        record("connect max", seconds[-1] * 1000, "ms")
    assert failed == 0, f"{failed} of {CONNECTS} connects took longer than CONNECT_TIMEOUT"
