"""The fault rows that cut a worker off from its database, each converging under the oracle
(docs/spec/acceptance.md#fault-injection): two workers, a and b, each with `PubSubBackend`
through a Toxiproxy of its own, against each of CI's servers, and each on one PostgreSQL
database through a proxy of its own (`postgres_databases`).

Bob's page is a page of notes on a, with verify mode on. a's database proxy goes down for
2 minutes while the bus stays up. b keeps its database, so every write, and the publish
`services.rename_note` makes for it, goes through b: `refresh()` asks its connection for
autocommit (`transaction.on_commit`), so a worker without its database publishes nothing.
A probe needs no database, so a renders one during the outage for a test to inject.

Every random delay of the client is at the bottom of its range until the database returns,
so the retries and handovers of the 2 minutes come when the tests count on them: a failed
refresh is retried after 3, 6, 12, 24, 48 and then 60 s, and the handovers of a stream that
reports failed refs come after 1, 2, 4 … s, doubled per consecutive stream
(docs/spec/client.md#results, docs/spec/client.md#unsubscribed-refs). After the return,
row 2 draws them at the top (`HIGH`). Every test ends with the oracle, and with the page
audited.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.oracle import ORACLE_SETTINGS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import PROMPT_MS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import audit
from tests.browser.streams import HELPERS
from tests.browser.streams import insert
from tests.browser.streams import refs_of
from tests.browser.streams import render_probe
from tests.browser.streams import streams
from tests.workers import create_note
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Page

    from tests.browser.oracle import Oracle
    from tests.bus_fixtures import Served
    from tests.workers import Worker

FAULT = "acceptance.md#fault-injection"
OUTAGE_SECONDS = 120
# The invariant's T, and the bounds of a fragment whose refresh failed during the fault, and
# of one whose ref raised at connect and whose refresh failed
# (docs/spec/acceptance.md#the-freshness-invariant).
T_MS = 15_000
FAILED_BOUND_MS = 60_000 + T_MS
RAISED_BOUND_MS = 70_000 + T_MS
# A raising ref whose refresh failed is subscribed again within this of the database's return.
SUBSCRIBED_MS = 70_000
# When b writes and publishes during the outage, in seconds from its start. A failure while
# a retry is pending schedules none, so the first one sets every retry: from 23 s they fail
# at 26, 32, 44, 68 and 116 s, and the next comes 56 s after the return. A retry cap past
# about 79 s misses the bound.
PUBLISHES_AT = (23, 50, 85, 115)
# When the probes are injected. The first one's stream refreshes the note at 22 s, so its
# retries fail at 25, 31, 43, 67 and 115 s, and recover 55 s after the return. The second
# one's stream, the eighth in a row to report the failed ref, asks for a 128 s backoff,
# which would end well past 70 s after the return.
FIRST_INJECTION_AT = 22
SECOND_INJECTION_AT = 100
# The shorter handover's random delay at the top of its 1 to 10 s, drawn after the return:
# with the recovering retry at 55 s, it subscribes the note in 65 s.
HIGH = "Math.random = () => 0.999"
# Long enough for a warning the stream wrongly sends after its first frame to arrive.
QUIET_MS = 1000
SETUP_SECONDS = 60
TIMEOUT_SECONDS = OUTAGE_SECONDS + (RAISED_BOUND_MS + SCRIPT_MS) // 1000 + SETUP_SECONDS + 60

# The client's line for a stream that reported failed refs, which gives the handover's delay.
TRIED_AGAIN = re.compile(r"raised for \d+ refs at connect;.* tried again in (\d+) s:")
# Keys go to the page as strings: a note's pk is past what a JavaScript number holds exactly.
# The version a fragment's wrapper shows, or null while there is none.
VERSION = """([name, key]) => document.querySelector(`[data-lf-fragment="${name}"][data-lf-key="${key}"]`)
  ?.getAttribute('data-lf-version') ?? null"""
STALE = """(key) => document.querySelector(`[data-lf-fragment="testapp.note"][data-lf-key="${key}"]`)
  .hasAttribute('data-lf-stale')"""
# A stream created after `after` whose URL subscribes `ref`, open for `quiet` ms past its first
# frame with no warning naming the ref: its index, or false.
SUBSCRIBES = """([ref, after, quiet]) => {
  const i = lf.streams.findIndex((s) => s.created > after && s.opened !== null && s.closed === null
    && new URL(s.url, location.href).searchParams.getAll('f').includes(ref)
    && s.frames.length > 0 && performance.now() - s.frames[0].at > quiet
    && !s.frames.some((f) => f.type === 'warning' && JSON.parse(f.data).failed_refs?.includes(ref)));
  return i >= 0 && i;
}"""


@pytest.fixture
def worker_options() -> list[str]:
    return serve_options(settings={**ORACLE_SETTINGS})


@pytest.fixture
def worker_database(postgres_databases: Callable[[], Served]) -> Callable[[], Served]:
    return postgres_databases


def note_ref(pk: int) -> str:
    return f"testapp.note:{pk}"


def rename(worker: Worker, pk: int, title: str) -> None:
    """Renames the note through `worker`, which publishes its topic."""
    assert worker.post(f"/notes/{pk}/rename/", {"title": title}) == (HTTPStatus.OK, "renamed")


def new_probe(worker: Worker) -> str:
    key = uuid.uuid4().hex
    set_version(worker, key, "v1")
    return key


def set_version(worker: Worker, key: str, version: str) -> None:
    """Sets the probe's version on `worker`, where it lives, and publishes nothing."""
    assert worker.post(f"/probes/{key}/version/", {"version": version}) == (HTTPStatus.OK, "set")


def publish(worker: Worker, key: str) -> None:
    assert worker.post(f"/probes/{key}/publish/", {}) == (HTTPStatus.OK, "published")


def open_notes(page: Page, worker: Worker, notes: list[int]) -> None:
    """A page of `notes` on `worker`, verify mode on, every random delay at its lowest, once
    its stream is open."""
    page.add_init_script(NO_JITTER)
    page.add_init_script(HELPERS)
    page.goto(f"{worker.url}/live/?{'&'.join(f'note={pk}' for pk in notes)}&verify=1")
    page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)


def retried_in(errors: list[str]) -> list[int]:
    """The delay, in seconds, of each failed-ref handover the client logged."""
    return [int(found[1]) for error in errors if (found := TRIED_AGAIN.search(error))]


def page_now(page: Page) -> float:
    now: float = page.evaluate("performance.now()")
    return now


def wait_until(page: Page, deadline: float) -> None:
    """Waits until `time.monotonic()` reaches `deadline`."""
    page.wait_for_timeout(max(deadline - time.monotonic(), 0) * 1000)


def left(page: Page, since: float, bound: float) -> float:
    """What is left, in ms, of `bound` counted from the page time `since`."""
    return max(bound - (page_now(page) - since), 1)


def shows(page: Page, name: str, key: object, version: str, timeout: float) -> None:
    page.wait_for_function(f"(args) => ({VERSION})(args) === args[2]", arg=[name, str(key), version], timeout=timeout)


def refreshes(page: Page, pk: int, after: float) -> list[dict[str, Any]]:
    """The refresh-view requests of the note sent after the page time `after`."""
    found: list[dict[str, Any]] = page.evaluate(
        "([key, after]) => lf.refreshesOf(key).filter((r) => r.sent > after)", [str(pk), after]
    )
    return found


# ---- Database unavailable for 2 minutes while publishes arrive ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(TIMEOUT_SECONDS)
def test_a_refresh_failing_through_a_2_minute_database_outage_converges_without_a_publish(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker]
) -> None:
    a, b = workers
    assert a.database_proxy is not None
    notes = [create_note(a), create_note(a)]
    open_notes(page, a, notes)
    titles: dict[int, str] = {}

    a.database_proxy.down()
    down = page_now(page)
    started = time.monotonic()
    published = []
    for n, at in enumerate(PUBLISHES_AT):
        wait_until(page, started + at)
        published.append(page_now(page))
        for pk in notes:
            titles[pk] = f"outage {n}"
            rename(b, pk, titles[pk])
    wait_until(page, started + OUTAGE_SECONDS)
    up = page_now(page)
    sent = {pk: refreshes(page, pk, down) for pk in notes}
    stale = [page.evaluate(STALE, str(pk)) for pk in notes]
    a.database_proxy.up()

    for pk in notes:
        # Each publish's refresh, sent at once, and the retries between them: every one
        # answered before the return was the refresh view's 500.
        assert all(any(at < request["sent"] < at + PROMPT_MS for request in sent[pk]) for at in published)
        assert {request["status"] for request in sent[pk] if request["done"] is not None} == {
            HTTPStatus.INTERNAL_SERVER_ERROR
        }
    assert stale == [True, True]
    # Nothing is published from here on: only the retries bring the notes current.
    for pk in notes:
        shows(page, "testapp.note", pk, titles[pk], timeout=left(page, up, FAILED_BOUND_MS))
    assert [page.evaluate(STALE, str(pk)) for pk in notes] == [False, False]
    oracle.check()
    audit(page)


# ---- Database unavailable for 2 minutes while streams connect ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(TIMEOUT_SECONDS)
def test_a_ref_raising_at_connect_through_a_2_minute_database_outage_is_subscribed_again_within_70_s(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker]
) -> None:
    a, b = workers
    assert a.database_proxy is not None
    pk = create_note(a)
    ref = note_ref(pk)
    errors: list[str] = []
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    open_notes(page, a, [pk])
    first, second = new_probe(a), new_probe(a)

    a.database_proxy.down()
    down = page_now(page)
    started = time.monotonic()
    # An injected fragment: the handover's stream connects without the database.
    wait_until(page, started + FIRST_INJECTION_AT)
    insert(page, render_probe(page, first), target="#notes")
    page.wait_for_function(
        "(ref) => lf.streams.some((s) => s.frames.some((f) => f.type === 'warning'"
        " && JSON.parse(f.data).failed_refs?.includes(ref)))",
        arg=ref,
        timeout=SCRIPT_MS,
    )
    wait_until(page, started + SECOND_INJECTION_AT)
    insert(page, render_probe(page, second), target="#notes")
    wait_until(page, started + OUTAGE_SECONDS)
    up = page_now(page)
    found = streams(page)
    sent = refreshes(page, pk, down)
    backoff_ms = retried_in(errors)[-1] * 1000
    a.database_proxy.up()
    page.evaluate(HIGH)
    # Published right after the return, while no stream subscribes the note.
    rename(b, pk, "returned")
    set_version(a, first, "v2")
    publish(b, first)

    reported = [
        stream
        for stream in found
        if stream["created"] > down and any(frame["type"] == "warning" for frame in stream["frames"])
    ]
    # The streams of both injections, and the handovers between them, each reported the
    # note, and only it, as failed.
    assert len(reported) > len((first, second))
    assert all(ref in refs_of(stream) for stream in reported)
    warnings = [
        json.loads(frame["data"]) for stream in reported for frame in stream["frames"] if frame["type"] == "warning"
    ]
    assert all(warning == {"failed_refs": [ref]} for warning in warnings)
    # Its refresh failed: the catch-up of each such stream, and its retries.
    assert {request["status"] for request in sent if request["done"] is not None} == {HTTPStatus.INTERNAL_SERVER_ERROR}
    # The backoff the last report asked for ends past the bound: only the shorter handover
    # after the note's refresh recovers subscribes it in time.
    last_report = max(frame["at"] for stream in reported for frame in stream["frames"] if frame["type"] == "warning")
    assert last_report + backoff_ms > up + SUBSCRIBED_MS

    shows(page, "testapp.probe", first, "v2", timeout=T_MS)
    index = page.wait_for_function(
        SUBSCRIBES, arg=[ref, up, QUIET_MS], timeout=left(page, up, SUBSCRIBED_MS) + QUIET_MS
    )
    subscribed = streams(page)[index.json_value()]
    assert subscribed["created"] - up <= SUBSCRIBED_MS
    shows(page, "testapp.note", pk, "returned", timeout=left(page, up, RAISED_BOUND_MS))
    # Subscribed again: the next publish reaches it live.
    rename(b, pk, "subscribed")
    shows(page, "testapp.note", pk, "subscribed", timeout=T_MS)
    oracle.check()
    audit(page)
