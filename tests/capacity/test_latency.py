"""Alice→Bob latency across two processes of one deployment, on the Redis backend.

docs/spec/acceptance.md#capacity-and-endurance: a latency runs from the commit of the write
to the end of the swap in the viewer's page. Alice writes through worker `a`, whose view
answers when the write committed; Bob's page, in Chromium, is served by worker `b`, and
stamps the time each new title lands in it. Both clocks are the machine's.
"""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.capacity.driver import STREAM
from tests.capacity.driver import quantile
from tests.capacity.driver import rename_timed
from tests.workers import create_note

if TYPE_CHECKING:
    from playwright.sync_api import Page

    from tests.capacity.results import Results
    from tests.workers import Worker

SCENARIO = "Alice→Bob latency, two processes, Redis backend"
WRITES = 100
# Past the client's 250 ms jitter and a swap's settle: a write never finds the one before
# still in flight, which the client would coalesce with it.
BETWEEN_WRITES_SECONDS = 0.3
SWAP_MS = 10_000
P50_AT_MOST_MS = 300
P99_AT_MOST_MS = 500

# Each text the note's fragment shows, with `Date.now()` when it landed in the DOM.
SWAPS = """
window.lfSwaps = [];
new MutationObserver(() => {
  const note = document.querySelector('#notes .note');
  if (note === null) return;
  const text = note.textContent.trim();
  const last = window.lfSwaps.at(-1);
  if (last === undefined || last.text !== text) window.lfSwaps.push({text, at: Date.now()});
}).observe(document, {subtree: true, childList: true, characterData: true});
"""


def swapped_at(page: Page, title: str) -> float:
    """When `title` landed in the page, in ms since the epoch."""
    page.wait_for_function("(title) => window.lfSwaps.some((s) => s.text === title)", arg=title, timeout=SWAP_MS)
    return float(page.evaluate("(title) => window.lfSwaps.find((s) => s.text === title).at", title))


@pytest.mark.spec("acceptance.md#capacity-and-endurance")
@pytest.mark.timeout(300)
def test_alice_to_bob_latency_across_two_processes(
    capacity_workers: tuple[Worker, Worker], page: Page, results: Results
) -> None:
    alice, bob = capacity_workers
    pk = create_note(alice)
    page.add_init_script(SWAPS)
    streams: list[str] = []
    page.on("request", lambda request: streams.append(request.url) if STREAM in request.url else None)
    page.goto(f"{bob.url}/live/?note={pk}")
    # A first write, not measured, lands once Bob's stream is subscribed and its worker's
    # listener connected.
    first = uuid.uuid4().hex
    rename_timed(alice, pk, first)
    swapped_at(page, first)

    latencies = []
    for _ in range(WRITES):
        time.sleep(BETWEEN_WRITES_SECONDS)
        title = uuid.uuid4().hex
        committed = rename_timed(alice, pk, title)
        latencies.append(swapped_at(page, title) - committed)

    # Two processes: Bob's stream is on his worker, and every write went through Alice's.
    assert streams, "Bob's page opened no stream"
    assert all(url.startswith(f"{bob.url}/") for url in streams), streams
    assert alice.url != bob.url

    p50, p99 = quantile(latencies, 0.5), quantile(latencies, 0.99)
    met = {"p50": p50 < P50_AT_MOST_MS, "p99": p99 < P99_AT_MOST_MS}
    record = results.recorder(SCENARIO)
    record("writes", WRITES, "")
    record("latency p50", p50, "ms", f"< {P50_AT_MOST_MS}", met=met["p50"])
    record("latency p99", p99, "ms", f"< {P99_AT_MOST_MS}", met=met["p99"])
    record("latency max", max(latencies), "ms")
    assert min(latencies) > 0, f"a swap before its write's commit: {min(latencies):.1f} ms"
    unmet = [name for name, held in met.items() if not held]
    assert unmet == [], f"targets not met: {unmet}; see the capacity table"
