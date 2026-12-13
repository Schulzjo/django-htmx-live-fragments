"""Steady cost of rotation at 1,000 tabs, on pages with no publish: the required test
`stream rotation cost`.

docs/spec/acceptance.md#capacity-and-endurance: "< 1 extra render per second (the handover
sends no refresh-all)". Each tab hands over as the client does on `rotate`
(docs/spec/stream.md#stream-lifecycle): it opens a new stream from its last id, and closes
the old one once the new one is open. A render is a refresh a tab makes. With
`STREAM_MAX_AGE` at 20 s, each tab rotates about three times in the minute measured; a
handover that fell back to `refresh-all` would cost 1,000 renders a wave.

Every note is renamed once before the tabs open, so each page's topic has a last-published
time: a catch-up that refreshed every topic with one, whenever it was published, would
cost a render per handover. The minute starts after a warm-up past `LIVENESS_INTERVAL` +
`CATCH_UP_MARGIN` (15 s) since those renames: a resume refreshes again the refs published in
that window before its id, which is a cost of the renames, not of rotation.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

import pytest

from tests.capacity import driver
from tests.capacity.tabs import Tabs
from tests.workers import rename

if TYPE_CHECKING:
    from tests.capacity.results import Results
    from tests.workers import Worker

SCENARIO = "Steady cost of rotation at 1,000 tabs, on pages with no publish"
TABS = 1000
CONCURRENCY = 100
# `rotating_worker`'s STREAM_MAX_AGE, randomised by ±20%: about three rotations a tab a minute.
WARM_UP_SECONDS = 25
WINDOW_SECONDS = 60
RENDERS_PER_SECOND_UNDER = 1.0


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.spec("stream.md#stream-lifecycle")
@pytest.mark.required("stream rotation cost")
@pytest.mark.timeout(600)
def test_steady_cost_of_rotation_at_a_thousand_tabs(rotating_worker: Worker, results: Results) -> None:
    worker = rotating_worker
    pks = driver.create_notes(worker, TABS)
    for pk in pks:
        rename(worker, pk)
    published = time.monotonic()
    refs = [f"testapp.note:{pk}" for pk in pks]

    async def scenario() -> None:
        async with Tabs(worker.url) as crowd:
            await crowd.open(refs, concurrency=CONCURRENCY)
            await asyncio.sleep(max(0.0, published + WARM_UP_SECONDS - time.monotonic()))
            started = time.monotonic()
            rotations_before = sum(tab.rotations for tab in crowd.tabs)
            await asyncio.sleep(WINDOW_SECONDS)
            ended = time.monotonic()
            rotations = sum(tab.rotations for tab in crowd.tabs) - rotations_before
            renders = [one for tab in crowd.tabs for one in tab.refreshes if started <= one.started_at < ended]
            refresh_alls = sum(len(tab.refresh_alls) for tab in crowd.tabs)
            reconnects = sum(len(tab.reconnects) for tab in crowd.tabs)

        per_second = len(renders) / (ended - started)
        met = {"renders": per_second < RENDERS_PER_SECOND_UNDER, "refresh-all": refresh_alls == 0}
        record = results.recorder(SCENARIO)
        record("rotations", rotations, "", f">= {TABS}")
        record("extra renders", per_second, "per s", f"< {RENDERS_PER_SECOND_UNDER:g}", met=met["renders"])
        record("refresh-all received", refresh_alls, "", "0", met=met["refresh-all"])
        record("streams that ended without a rotation", reconnects, "")

        assert rotations >= TABS, f"only {rotations} rotations in {WINDOW_SECONDS} s"
        unmet = [name for name, held in met.items() if not held]
        assert unmet == [], f"targets not met: {unmet}; see the capacity table"

    driver.run(scenario())
