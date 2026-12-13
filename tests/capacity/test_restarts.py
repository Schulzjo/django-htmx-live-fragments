"""SIGTERM one of four workers with 1,000 tabs connected, which its supervisor replaces.

Two rows of docs/spec/acceptance.md are this one act. "Rolling restart of one of four
workers, 1,000 tabs" (#capacity-and-endurance): "every tab converges within the invariant's
bounds; the reconnect wave lasts at least 5 s (the jitter works)". "SIGTERM one worker with
1,000 tabs connected" (#fault-injection): "reconnects spread over the `retry:` range rather
than a single spike", run as every fault row is, once per bus server and with Toxiproxy
between the workers and the bus.

The four processes serve one port, as `uvicorn --workers 4` does. The stopped one closes its
streams after its graceful shutdown (docs/spec/stream.md#stream-lifecycle, "server
shutdown"), and each of its tabs retries after the `retry:` its stream sent, as EventSource
does, with `Last-Event-ID`, on whichever process accepts it. Notes are renamed while that
happens; a tab has converged when it shows the version the oracle's `versions` view reads,
within T of the later of the last write and the replacement process serving.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from typing import TYPE_CHECKING

import pytest

from tests.capacity import driver
from tests.capacity import measures
from tests.capacity.conftest import POOLED_PROCESSES
from tests.capacity.tabs import Tabs
from tests.workers import rename

if TYPE_CHECKING:
    from tests.capacity.results import Results
    from tests.workers import Worker

RESTART = "Rolling restart of one of four workers, 1,000 tabs"
SIGTERM = "SIGTERM one worker with 1,000 tabs connected"
TABS = 1000
CONCURRENCY = 100
WRITES = 100
WRITE_SECONDS = 6
# docs/spec/acceptance.md#the-freshness-invariant
T_SECONDS = 15
WAVE_AT_LEAST_SECONDS = 5
# The most reconnects any one second may hold: `retry:` spreads them over 1 to 10 s, so a
# second holds about a ninth; the same `retry:` for every stream would put them in one.
SPIKE_AT_MOST = 0.25
# The stopped process's share of the tabs, at the least, for the wave to say anything.
DROPPED_AT_LEAST = TABS // 10
# The server's `retry:` range, in seconds (docs/spec/wire-format.md#frames).
RETRY_RANGE = (1.0, 10.0)


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.spec("acceptance.md#fault-injection")
@pytest.mark.timeout(600)
def test_sigterm_one_of_four_workers_with_a_thousand_tabs(
    proxied_pooled_worker: Worker, bus_name: str, results: Results
) -> None:
    worker = proxied_pooled_worker
    refs = [f"testapp.note:{pk}" for pk in driver.create_notes(worker, TABS)]
    renamed = refs[:: TABS // WRITES]

    async def scenario() -> None:
        async with Tabs(worker.url) as crowd:
            await crowd.open(refs, concurrency=CONCURRENCY)
            served = await asyncio.to_thread(measures.worker_pids, worker, POOLED_PROCESSES)
            # The process that answered most often, which most likely holds the most streams.
            stopped = served.most_common(1)[0][0]
            os.kill(stopped, signal.SIGTERM)
            killed = time.monotonic()
            for index, ref in enumerate(renamed):
                await asyncio.sleep(max(0.0, killed + index * WRITE_SECONDS / WRITES - time.monotonic()))
                await asyncio.to_thread(rename, worker, int(ref.partition(":")[2]))
            last_write = time.monotonic()
            replaced = await asyncio.to_thread(measures.replaced, worker, stopped, POOLED_PROCESSES)
            healthy = max(last_write, replaced)
            await asyncio.sleep(max(0.0, healthy + T_SECONDS - time.monotonic()))
            current = await asyncio.to_thread(measures.versions, worker, refs)
            shown = {tab.ref: (tab.shown, tab.changed_at) for tab in crowd.tabs}
            reconnects = [tab.reconnects[0] for tab in crowd.tabs if tab.reconnects]

        stale = [ref for ref in refs if shown[ref][0] != current[ref]]
        converged = [changed - healthy for ref in renamed if (changed := shown[ref][1]) is not None]
        sent = sorted(one.requested_at for one in reconnects)
        span = sent[-1] - sent[0] if sent else 0.0
        spike = max((sum(1 for t in sent if start <= t < start + 1) for start in sent), default=0) / max(len(sent), 1)
        retries = [one.retry for one in reconnects]
        late = [one for one in reconnects if one.requested_at - one.dropped_at < one.retry]
        met = {
            "converged": stale == [],
            "dropped": len(reconnects) >= DROPPED_AT_LEAST,
            "wave": span >= WAVE_AT_LEAST_SECONDS,
            "spike": spike <= SPIKE_AT_MOST,
            "retry": all(RETRY_RANGE[0] <= retry <= RETRY_RANGE[1] for retry in retries) and late == [],
        }
        for scenario_name in (RESTART, SIGTERM):
            record = results.recorder(f"{scenario_name} ({bus_name})")
            record("tabs not current T after the restart", len(stale), "", "0", met=met["converged"])
            if converged:
                record("renamed notes' tabs current, latest", max(converged), "s after the restart")
            record("tabs whose stream ended", len(reconnects), "", f">= {DROPPED_AT_LEAST}", met=met["dropped"])
            if scenario_name == RESTART:
                record("reconnect wave", span, "s", f">= {WAVE_AT_LEAST_SECONDS}", met=met["wave"])
            else:
                record(
                    "reconnects in the busiest second", spike * 100, "%", f"<= {SPIKE_AT_MOST:.0%}", met=met["spike"]
                )
                record("retry: sent, lowest", min(retries, default=0), "s", f">= {RETRY_RANGE[0]:g}", met=met["retry"])
                record("retry: sent, highest", max(retries, default=0), "s", f"<= {RETRY_RANGE[1]:g}", met=met["retry"])

        assert all(one.opened_at is not None for one in reconnects), "a tab whose stream ended never got another"
        unmet = [name for name, held in met.items() if not held]
        assert unmet == [], f"targets not met: {unmet}; see the capacity table; stale: {stale[:3]}"

    driver.run(scenario())
