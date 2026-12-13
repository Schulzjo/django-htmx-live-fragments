"""Bus outage with 1,000 tabs on four workers: stop the bus for 30 s, restart it.

docs/spec/acceptance.md#capacity-and-endurance: "every tab converges within the
invariant's bounds; the `refresh-all` wave lasts at least 4 s; database pool never
exhausted". The tabs are the load driver's, each acting as the client does
(`tests/capacity/tabs.py`), and each showing a note of its own. A tab has converged when the
version it shows is the one the oracle's `versions` view reads from the database
(docs/spec/acceptance.md#the-freshness-invariant). A publish made while the bus is down
records nothing, so only the listeners' `refresh-all`, once they have reconnected, brings
the renamed notes' tabs current. Its bound is T from when the bus answers again: the
listener is back within 7 s of it (docs/spec/backends.md#the-two-backends), and the client
spreads the wave over 5 s.
"""

from __future__ import annotations

import asyncio
import time
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from tests.capacity import driver
from tests.capacity import measures
from tests.capacity.conftest import POOLED_PROCESSES
from tests.capacity.tabs import Tabs
from tests.workers import rename

if TYPE_CHECKING:
    from tests.capacity.conftest import BusStop
    from tests.capacity.results import Results
    from tests.workers import Worker

SCENARIO = "Bus outage with 1,000 tabs on four workers"
TABS = 1000
CONCURRENCY = 100
OUTAGE_SECONDS = 30
# Notes renamed while the bus is down, one in every ten tabs.
WRITES = 100
# docs/spec/acceptance.md#the-freshness-invariant
T_SECONDS = 15
WAVE_AT_LEAST_SECONDS = 4


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.timeout(600)
def test_bus_outage_with_a_thousand_tabs_on_four_workers(
    pooled_worker: Worker, bus_stop: BusStop, results: Results
) -> None:
    worker = pooled_worker
    refs = [f"testapp.note:{pk}" for pk in driver.create_notes(worker, TABS)]
    renamed = refs[:: TABS // WRITES]

    async def scenario() -> None:
        async with Tabs(worker.url) as crowd:
            await crowd.open(refs, concurrency=CONCURRENCY)
            await asyncio.to_thread(bus_stop.stop)
            stopped = time.monotonic()
            for ref in renamed:
                # A publish that fails is logged, and the write still answers 2xx.
                await asyncio.to_thread(rename, worker, int(ref.partition(":")[2]))
            await asyncio.sleep(max(0.0, stopped + OUTAGE_SECONDS - time.monotonic()))
            back = await asyncio.to_thread(bus_stop.start)
            await asyncio.sleep(max(0.0, back + T_SECONDS - time.monotonic()))
            current = await asyncio.to_thread(measures.versions, worker, refs)
            shown = {tab.ref: (tab.shown, tab.changed_at) for tab in crowd.tabs}
            refresh_alls = [len(tab.refresh_alls) for tab in crowd.tabs]
            wave = [one.started_at for tab in crowd.tabs for one in tab.refreshes if one.cause == "refresh-all"]
            failed = [
                one
                for tab in crowd.tabs
                for one in tab.refreshes
                if one.error is not None or one.status != HTTPStatus.OK
            ]
            reconnected = sum(1 for tab in crowd.tabs if tab.reconnects)
        pool = await asyncio.to_thread(measures.pool_stats, worker, POOLED_PROCESSES)

        stale = [ref for ref in refs if shown[ref][0] != current[ref]]
        converged = [changed - back for ref in renamed if (changed := shown[ref][1]) is not None]
        span = max(wave) - min(wave) if wave else 0.0
        met = {
            "converged": stale == [],
            "wave": span >= WAVE_AT_LEAST_SECONDS,
            "pool": pool.get("requests_errors", 0) == 0,
            "refresh-all": min(refresh_alls) >= 1,
        }
        record = results.recorder(SCENARIO)
        record("tabs not current T after the bus returned", len(stale), "", "0", met=met["converged"])
        if converged:
            record("renamed notes' tabs current, latest", max(converged), "s after the bus returned")
        record("tabs that got refresh-all", sum(1 for n in refresh_alls if n), "", f"{TABS}", met=met["refresh-all"])
        record("refresh-all wave", span, "s", f">= {WAVE_AT_LEAST_SECONDS}", met=met["wave"])
        record("refreshes that failed", len(failed), "")
        record("streams that ended", reconnected, "")
        record("requests that got no connection", pool.get("requests_errors", 0), "", "0", met=met["pool"])
        record("requests that waited for a connection", pool.get("requests_queued", 0), "")

        assert len(wave) >= TABS, f"only {len(wave)} refreshes followed refresh-all"
        unmet = [name for name, held in met.items() if not held]
        assert unmet == [], f"targets not met: {unmet}; see the capacity table; stale: {stale[:3]}"

    driver.run(scenario())
