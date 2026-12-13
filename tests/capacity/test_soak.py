"""Soak: 24 h at 200 tabs and 5 writes per second.

docs/spec/acceptance.md#capacity-and-endurance: "no growth in file descriptors or memory
after warm-up; zero oracle failures". One worker serves 200 load-driver tabs, each acting
as the client does (`tests/capacity/tabs.py`) and showing a note of its own, on the
package's default settings, so streams rotate as in production. Five times a second a note
picked at random is renamed through the worker. The oracle
(docs/spec/acceptance.md#the-freshness-invariant) runs throughout, in three parts:

- verify mode, as the client runs it (docs/spec/client.md#verify-mode): each tab checks its
  fragment every 60 s, waits T and then for an id past the fetched render when the versions
  differ, and reports a tab that still shows what it showed before;
- each check's fetched render against the database: the `versions` view read before and
  after the fetch, when the two agree, must give the version the render shows;
- once the writes stop, every tab shows the version the database gives, T after the last
  write.

The worker's memory and file descriptors are sampled from outside it; after the warm-up,
the first quarter of the run and at most an hour, the median of the last tenth of the
samples is compared with the median of the first tenth.

`LF_TEST_SOAK_SECONDS` sets the length, 600 by default, which the capacity workflow runs. A
hosted runner's job stops at 6 h, so the 24 h row runs by hand:
`LF_TEST_SOAK_SECONDS=86400 uv run pytest -m capacity tests/capacity/test_soak.py`. Growth is
judged on a run of 24 h or more; a shorter one records it.
"""

from __future__ import annotations

import asyncio
import os
import random
import statistics
import time
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from tests.capacity import driver
from tests.capacity import measures
from tests.capacity import process
from tests.capacity.tabs import Check
from tests.capacity.tabs import Tab
from tests.capacity.tabs import Tabs
from tests.workers import rename

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

    from tests.capacity.results import Results
    from tests.workers import Worker

SCENARIO = "Soak: 24 h at 200 tabs and 5 writes per second"
SECONDS = float(os.environ.get("LF_TEST_SOAK_SECONDS", "600"))
GATED_FROM_SECONDS = 24 * 3600
TABS = 200
CONCURRENCY = 50
WRITES_PER_SECOND = 5
# The write rate is held within 2% of the row's.
WRITE_RATE_AT_LEAST = WRITES_PER_SECOND / 1.02
# Verify mode's turn (docs/spec/client.md#verify-mode); each tab is a page of one fragment.
TURN_SECONDS = 60
# docs/spec/acceptance.md#the-freshness-invariant
T_SECONDS = 15
WARM_UP_AT_MOST_SECONDS = 3600.0
# About 720 samples in a run, at most one every 5 s.
SAMPLE_SECONDS = max(5.0, SECONDS / 720)
GROWTH_AT_MOST = 0.10
# The final comparison takes what the tabs show T after the last write, within this.
COMPARED_LATE_AT_MOST_SECONDS = 2
# The outcomes of a check that compared the tab with a fresh render.
CHECKED = {"fresh", "caught up", "reported"}


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.timeout(SECONDS + 900)
def test_soak_at_200_tabs_and_5_writes_per_second(capacity_worker: Worker, results: Results) -> None:
    assert SECONDS > 0, "LF_TEST_SOAK_SECONDS must be positive"
    worker = capacity_worker
    assert worker.process is not None
    pid = worker.process.pid
    pks = driver.create_notes(worker, TABS)
    refs = [f"testapp.note:{pk}" for pk in pks]
    samples: list[process.Sample] = []
    checks: list[Check] = []
    writes: list[float] = []

    async def versions(ref: str) -> str | None:
        return (await asyncio.to_thread(measures.versions, worker, [ref]))[ref]

    async def scenario() -> None:
        async with Tabs(worker.url) as crowd:
            await crowd.open(refs, concurrency=CONCURRENCY)
            started = time.monotonic()
            until = started + SECONDS
            async with asyncio.TaskGroup() as group:
                writing = group.create_task(_write(worker, pks, writes, until))
                group.create_task(_sample(pid, samples, until))
                for tab in crowd.tabs:
                    group.create_task(_verify(crowd, tab, versions, checks, until))
                # In the group: a check still waiting at the end doesn't hold the comparison back.
                await writing
                await asyncio.sleep(max(0.0, writes[-1] + T_SECONDS - time.monotonic()))
                compared_after = time.monotonic() - writes[-1]
                shown = {tab.ref: tab.shown for tab in crowd.tabs}
                current = await asyncio.to_thread(measures.versions, worker, refs)
            measured = _tally(crowd.tabs)
        judge(
            started=started,
            samples=samples,
            checks=checks,
            writes=writes,
            current=current,
            shown=shown,
            measured=measured,
            compared_after=compared_after,
            results=results,
            seconds=SECONDS,
        )

    driver.run(scenario())


async def _write(worker: Worker, pks: list[int], writes: list[float], until: float) -> None:
    """Renames a note picked at random `WRITES_PER_SECOND` times a second until `until`, each
    write's end in `writes`."""
    started = time.monotonic()
    while (due := started + len(writes) / WRITES_PER_SECOND) < until:
        await asyncio.sleep(max(0.0, due - time.monotonic()))
        await asyncio.to_thread(rename, worker, random.choice(pks))  # noqa: S311
        writes.append(time.monotonic())


async def _verify(
    crowd: Tabs, tab: Tab, versions: Callable[[str], Awaitable[str | None]], checks: list[Check], until: float
) -> None:
    """Verify mode's turns on `tab` until `until`, a check every `TURN_SECONDS` unless the
    last one is still waiting, each in `checks`."""
    await asyncio.sleep(random.uniform(0, TURN_SECONDS))  # noqa: S311 (the pages opened at different times)
    while time.monotonic() < until:
        turn = time.monotonic()
        checks.append(await crowd.verify(tab, wait=T_SECONDS, versions=versions))
        await asyncio.sleep(max(0.0, min(turn + TURN_SECONDS, until) - time.monotonic()))


async def _sample(pid: int, samples: list[process.Sample], until: float) -> None:
    while time.monotonic() < until:
        samples.append(await asyncio.to_thread(process.sample, pid))
        await asyncio.sleep(SAMPLE_SECONDS)


def _tally(tabs: list[Tab]) -> dict[str, int]:
    return {
        "refreshes that failed": sum(
            1 for tab in tabs for one in tab.refreshes if one.error is not None or one.status != HTTPStatus.OK
        ),
        "refresh-all received": sum(len(tab.refresh_alls) for tab in tabs),
        "rotations": sum(tab.rotations for tab in tabs),
        "streams that ended without a rotation": sum(len(tab.reconnects) for tab in tabs),
    }


def judge(  # noqa: PLR0913
    *,
    started: float,
    samples: list[process.Sample],
    checks: list[Check],
    writes: list[float],
    current: dict[str, str | None],
    shown: dict[str, str | None],
    measured: dict[str, int],
    compared_after: float,
    results: Results,
    seconds: float,
) -> None:
    """Records the measures of a soak of `seconds` that started at `started`, whose tabs
    `shown` were taken `compared_after` seconds after the last write, then asserts its
    targets: growth only on a run of `GATED_FROM_SECONDS` or more."""
    gated = seconds >= GATED_FROM_SECONDS
    warm_up = min(WARM_UP_AT_MOST_SECONDS, seconds / 4)
    warm = [one for one in samples if one.at >= started + warm_up]
    assert len(warm) >= 10, f"{len(warm)} samples after warm-up"  # noqa: PLR2004
    memory = measures.growth([float(one.rss) for one in warm])
    fds = measures.growth([float(one.fds) for one in warm])
    reported = [check for check in checks if check.outcome == "reported"]
    differing = [check for check in checks if check.differs_from_database]
    stale = sorted(ref for ref, version in current.items() if shown[ref] != version)
    checked = {check.ref for check in checks if check.outcome in CHECKED}
    rate = (len(writes) - 1) / (writes[-1] - writes[0])
    met: dict[str, bool | None] = {
        "reported": reported == [],
        "differing": differing == [],
        "stale": stale == [],
        "compared": compared_after <= T_SECONDS + COMPARED_LATE_AT_MOST_SECONDS,
        "checked": len(checked) == len(current),
        "rate": rate >= WRITE_RATE_AT_LEAST,
        "memory": memory <= GROWTH_AT_MOST if gated else None,
        "fds": fds <= GROWTH_AT_MOST if gated else None,
    }
    growth_target = f"<= {GROWTH_AT_MOST:.0%}" + ("" if gated else f" (judged from {GATED_FROM_SECONDS // 3600} h)")
    record = results.recorder(SCENARIO)
    record("length", seconds / 3600, "h")
    record("write rate", rate, "per s", f">= {WRITE_RATE_AT_LEAST:.2f}", met=met["rate"])
    record("writes", len(writes), "")
    record("verify-mode reports", len(reported), "", "0", met=met["reported"])
    record("renders that differ from the database", len(differing), "", "0", met=met["differing"])
    record("tabs not current T after the last write", len(stale), "", "0", met=met["stale"])
    compared_target = f"<= {T_SECONDS + COMPARED_LATE_AT_MOST_SECONDS}"
    record("tabs compared after the last write", compared_after, "s", compared_target, met=met["compared"])
    record("tabs checked", len(checked), "", f"{len(current)}", met=met["checked"])
    for outcome in ("fresh", "caught up", "discarded", "refreshing", "not picked", "ended"):
        record(f"checks {outcome}", sum(1 for check in checks if check.outcome == outcome), "")
    record("memory growth after warm-up", memory * 100, "%", growth_target, met=met["memory"])
    record("file descriptor growth after warm-up", fds * 100, "%", growth_target, met=met["fds"])
    record("memory after warm-up", statistics.median(one.rss for one in warm) / 1024**2, "MB")
    record("file descriptors after warm-up", statistics.median(one.fds for one in warm), "")
    record("CPU after warm-up", process.cpu_share(warm[0], warm[-1]) * 100, "% of a core")
    for name, value in measured.items():
        record(name, value, "")

    unmet = [name for name, held in met.items() if held is False]
    assert unmet == [], (
        f"targets not met: {unmet}; see the capacity table; stale: {stale[:3]}, reported: {reported[:3]}"
    )
