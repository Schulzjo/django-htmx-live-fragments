"""Refs that come back: a failed ref whose refresh succeeds after failing runs the pending
failed-ref handover after a random 1 to 10 s, its count kept; a ref named in `skipped_refs`
whose refresh gets a marked 200 is on the page with nothing subscribed to it, and a handover
after a random 1 to 10 s, doubled per consecutive stream on which one came back, up to 5
minutes, subscribes it (docs/spec/client.md#unsubscribed-refs). The swapped-in element is
new (docs/spec/client.md#reconnecting), and a stream that opens while no element is new
cancels the pending came-back handover (docs/spec/client.md#subscribing).

A probe planned with `raises` has its `allowed()` raise in the stream connects the plan
names, one planned with `skips` has it return False there
(`tests/project/testapp/probes.py`); the page's render and the refresh view see it allowed.
Every page is audited when the test ends: one stream open, never two refreshes of one ref in
flight.
"""

from __future__ import annotations

import json
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest

from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import requests
from tests.browser.probes import until_ended
from tests.browser.probes import until_sent
from tests.browser.streams import FIRST_RETRY_MS
from tests.browser.streams import HELPERS
from tests.browser.streams import LONG_HEARTBEAT_SECONDS
from tests.browser.streams import RANDOM
from tests.browser.streams import RETRY_CAP_MS
from tests.browser.streams import Answers
from tests.browser.streams import Streams
from tests.browser.streams import at_of
from tests.browser.streams import created
from tests.browser.streams import first_frame_only
from tests.browser.streams import frame_types
from tests.browser.streams import heartbeat
from tests.browser.streams import insert
from tests.browser.streams import last_id_before
from tests.browser.streams import opened
from tests.browser.streams import random_at
from tests.browser.streams import ref
from tests.browser.streams import refs_of
from tests.browser.streams import render_probe
from tests.browser.streams import retry_ms
from tests.browser.streams import served
from tests.browser.streams import shows
from tests.browser.streams import since_of
from tests.browser.streams import streams
from tests.browser.streams import warned

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import Page

UNSUBSCRIBED = "client.md#unsubscribed-refs"
SUBSCRIBING = "client.md#subscribing"
RECONNECTING = "client.md#reconnecting"
# A failed refresh's first retry: a random 3 to 6 s (client.md#results).
REFRESH_RETRY_MS = (3000, 6000)
# Under Playwright's clock, only the steps the test takes in between.
CLOCK_SLACK_MS = 300
# A fan-out's jitter is at most 250 ms: past it, a refresh a frame asked for has been sent.
JITTER_MS = 300
# Past a timer's due time, under Playwright's clock.
PAST_MS = 700
# The came-back handover's delay at its top, about 10 s, and every other random delay at its
# bottom: only that delay is asked for from inside `cameBack`.
BACK_HIGH = "Math.random = () => (new Error().stack.includes('cameBack') ? 0.999 : 0);"
# What every message the client logs starts with.
PREFIX = "django-live-fragments:"
# The freshness invariant's bound (acceptance.md#the-freshness-invariant).
T_MS = 15_000


@pytest.fixture(scope="module")
def beating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("beating"), "beating", heartbeat()) as url:
        yield url


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A worker whose heartbeat outlasts what a test runs on Playwright's clock."""
    with served(
        tmp_path_factory.mktemp("steady"), "steady", heartbeat(HEARTBEAT_SECONDS=LONG_HEARTBEAT_SECONDS)
    ) as url:
        yield url


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    page.add_init_script(HELPERS)
    yield page
    audit(page)


@pytest.fixture
def probes(audited: Page, beating: str) -> Probes:
    return Probes(audited, beating)


@pytest.fixture
def steady_probes(audited: Page, steady: str) -> Probes:
    probes = Probes(audited, steady)
    audited.clock.install()
    return probes


def between(low: int, high: int, end: str) -> float:
    """A random delay of `low` to `high` ms, `Math.random` at `end`."""
    return low + RANDOM[end] * (high - low)


def warning_high(end: str) -> str:
    """The failed-ref handover's delay at its top, about 10 s doubled per report, and every
    other random delay at `end`: the warning's listener asks for the one, nothing else does."""
    return f"Math.random = () => (window.lf?.handling() === 'warning' ? {RANDOM['high']} : {RANDOM[end]});"


def logged(page: Page) -> list[str]:
    """Every console message of the page from now on, whatever its level."""
    messages: list[str] = []
    page.on("console", lambda message: messages.append(message.text))
    return messages


def fetched(page: Page, index: int) -> None:
    """Once stream `index`'s catch-up frame has asked for its refreshes, sends them: the fan-out
    waits a jitter of at most 250 ms on Playwright's clock."""
    page.wait_for_function(
        "(index) => lf.streams[index]?.frames.some((f) => f.type === 'refresh')", arg=index, timeout=SCRIPT_MS
    )
    page.clock.run_for(JITTER_MS)


def done(page: Page, key: str, index: int) -> float:
    """When the `index`th refresh of `key` ended, once it has."""
    return float(until_ended(page, key, index + 1)[index]["done"])


def over_budget(key: str) -> list[str]:
    """`key` and enough other refs to pass the URL budget: the refs left out of every stream's
    URL stay new, so no stream's open cancels a pending handover."""
    return [key, *(uuid.uuid4().hex for _ in range(120))]


def skipping_once(key: str) -> Callable[[str], str]:
    """A stream that names `key` in its catch-up frame and in `skipped_refs`, then ends;
    EventSource's own reconnect, 5 s later, once the refresh of `key` has long ended, follows."""

    def body(url: str) -> str:
        parts = urlsplit(url)
        since = since_of({"url": f"{parts.path}?{parts.query}"})
        return (
            f"retry: 5000\nid: {since}\nevent: refresh\ndata: {json.dumps([ref(key)])}\n\n"
            f"event: warning\ndata: {json.dumps({'skipped_refs': [ref(key)]})}\n\n"
        )

    return body


def quiet(page: Page, ms: float) -> None:
    """Runs Playwright's clock for `ms`, then lets the page act on it in real time."""
    page.clock.run_for(round(ms))
    page.wait_for_timeout(1000)


# Failed refs that recover.


@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.required("recovered ref")
@pytest.mark.parametrize("end", ["low", "high"])
def test_recovered_ref(steady_probes: Probes, end: str) -> None:
    probes = steady_probes
    a, r = probes.new(), probes.new(raises=[1, 0], statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    # An earlier stream reported r too: this stream's handover waits about 20 s.
    Answers(probes.page, first_frame_only(10, {"failed_refs": [ref(r)]}))
    open_page(probes, f=[a, r], init=warning_high(end))
    probes.page.wait_for_function(
        "() => lf.streams[0].frames.filter((f) => f.type === 'warning').length === 2", timeout=SCRIPT_MS
    )
    fetched(probes.page, 0)
    # The database is still down: the fetch fails, and the retry succeeds.
    done(probes.page, r, 0)
    retry = between(*REFRESH_RETRY_MS, end)
    probes.page.clock.run_for(round(retry) + JITTER_MS)
    recovered = done(probes.page, r, 1)
    shortcut = between(*FIRST_RETRY_MS, end)
    probes.page.clock.run_for(round(shortcut) + PAST_MS)
    found = created(probes.page, 2)
    opened(probes.page, 2)
    probes.publish(r)
    shows(probes.page, r, "3")

    assert retry + shortcut < retry_ms("high", 2)[1]
    assert found[1]["created"] - recovered == pytest.approx(shortcut, abs=CLOCK_SLACK_MS)
    assert refs_of(found[1]) == [ref(a), ref(r)]


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_recovery_keeps_the_count(steady_probes: Probes) -> None:
    probes = steady_probes
    r = probes.new(raises=[1, 1, 0], statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    open_page(probes, f=[r], init=warning_high("low"))
    warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, r, 0)
    probes.page.clock.run_for(REFRESH_RETRY_MS[0] + JITTER_MS)
    recovered = done(probes.page, r, 1)
    probes.page.clock.run_for(FIRST_RETRY_MS[0] + PAST_MS)
    assert created(probes.page, 2)[1]["created"] - recovered == pytest.approx(FIRST_RETRY_MS[0], abs=CLOCK_SLACK_MS)
    # The recovered handover's stream reports r again: its handover waits the second step.
    warning = warned(probes.page, 1)
    first, second = retry_ms("high", 2)
    quiet(probes.page, first + 1000)
    assert len(streams(probes.page)) == len(["the first", "the recovered handover's"])
    probes.page.clock.run_for(round(second - first))
    found = created(probes.page, 3)

    assert found[2]["created"] - warning["at"] == pytest.approx(second, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.parametrize("status", [HTTPStatus.OK, HTTPStatus.INTERNAL_SERVER_ERROR])
def test_a_failed_ref_whose_refresh_never_fails_or_always_fails_waits_out_the_backoff(
    steady_probes: Probes, status: int
) -> None:
    probes = steady_probes
    r = probes.new(raises=[1, 0], statuses=[status])
    open_page(probes, f=[r], init=warning_high("low"))
    warning = warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, r, 0)
    (delay,) = retry_ms("high", 1)
    # The retries of a refresh that always fails fail too. The clock runs on while the page acts.
    quiet(probes.page, delay - 2500)
    assert len(streams(probes.page)) == 1
    probes.page.clock.run_for(2500 + PAST_MS)
    found = created(probes.page, 2)

    assert found[1]["created"] - warning["at"] == pytest.approx(delay, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
def test_another_refs_recovery_doesnt_shorten_the_failed_ref_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    a = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    r = probes.new(raises=[1, 0])
    open_page(probes, f=[a, r], init=warning_high("low"))
    warning = warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, r, 0)
    # a, which the stream subscribes, fails, then succeeds.
    probes.publish(a)
    done(probes.page, a, 0)
    probes.page.clock.run_for(REFRESH_RETRY_MS[0] + JITTER_MS)
    done(probes.page, a, 1)
    (delay,) = retry_ms("high", 1)
    quiet(probes.page, FIRST_RETRY_MS[0] + PAST_MS)
    assert len(streams(probes.page)) == 1
    probes.page.clock.run_for(round(delay))
    found = created(probes.page, 2)

    assert found[1]["created"] - warning["at"] == pytest.approx(delay, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_recovery_never_postpones_the_failed_ref_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    r = probes.new(raises=[1, 0], statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    # Every delay at its top: the refresh succeeds about 6 s in, its shortcut would run 10 s
    # later, and the handover is due 4 s after it.
    open_page(probes, f=[r], init=random_at("high"))
    warning = warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, r, 0)
    probes.page.clock.run_for(round(between(*REFRESH_RETRY_MS, "high")) + JITTER_MS)
    done(probes.page, r, 1)
    (delay,) = retry_ms("high", 1)
    probes.page.clock.run_for(round(delay))
    found = created(probes.page, 2)

    assert found[1]["created"] - warning["at"] == pytest.approx(delay, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_recovery_while_a_handover_connects_shortens_the_failed_ref_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    r, x = probes.new(raises=[1, 0], statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK]), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=over_budget(r), init=warning_high("low"))
    warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, r, 0)
    # A change's handover connects while r recovers: r is a failed ref of the page's stream.
    held.holding = True
    insert(probes.page, render_probe(probes.page, x), first=True)
    probes.page.clock.run_for(100)
    held.wait()
    probes.page.clock.run_for(REFRESH_RETRY_MS[0])
    done(probes.page, r, 1)
    held.release()
    opened(probes.page, 2)
    # Left-out elements are still new: the change's stream keeps the failed-ref handover.
    quiet(probes.page, FIRST_RETRY_MS[0] + PAST_MS)

    assert len(streams(probes.page)) == len(["the first", "the change's", "the recovered handover's"])


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_recovery_after_the_failed_ref_handover_ran_shortens_nothing(steady_probes: Probes) -> None:
    probes = steady_probes
    r = probes.new(raises=[1, 0], statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    held = Streams(probes.page)
    open_page(probes, f=over_budget(r), init=random_at("low"))
    warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, r, 0)
    # The failed-ref handover runs, and its stream connects while r recovers.
    held.holding = True
    probes.page.clock.run_for(FIRST_RETRY_MS[0] + PAST_MS)
    held.wait()
    probes.page.clock.run_for(REFRESH_RETRY_MS[0])
    done(probes.page, r, 1)
    held.release()
    opened(probes.page, 2)
    quiet(probes.page, FIRST_RETRY_MS[1] + PAST_MS)

    assert len(streams(probes.page)) == len(["the first", "the failed-ref handover's"])


# Skipped refs that come back.


@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("skipped ref comes back")
@pytest.mark.parametrize("end", ["low", "high"])
@pytest.mark.timeout(60)
def test_skipped_ref_comes_back(probes: Probes, end: str) -> None:
    messages = logged(probes.page)
    a, s = probes.new(), probes.new(skips=[1, 0])
    open_page(probes, f=[a, s], init=random_at(end))
    warning = warned(probes.page, 0)
    # The catch-up frame named it, and its `allowed()` is true by the time of the fetch.
    back = done(probes.page, s, 0)
    swapped_at = at_of(probes.page, s)
    # Made in between: the first stream doesn't subscribe s.
    probes.publish(s)
    found = opened(probes.page, 2, timeout=T_MS)
    shows(probes.page, s, "2")
    found = streams(probes.page)

    assert warning["data"] == {"skipped_refs": [ref(s)]}
    delay = between(*FIRST_RETRY_MS, end)
    assert delay <= found[1]["created"] - back < delay + 2000
    assert since_of(found[1]) == min(swapped_at, last_id_before(probes.page, 1))
    assert refs_of(found[1]) == [ref(a), ref(s)]
    assert "warning" not in {frame["type"] for frame in found[1]["frames"]}
    # A skipped ref is ordinary: the client logs nothing.
    assert [message for message in messages if PREFIX in message] == []


@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.spec("client.md#results")
def test_a_skipped_ref_that_comes_back_with_the_same_version_is_kept_and_subscribed(probes: Probes) -> None:
    a, s = probes.new(), probes.new(skips=[1, 0])
    probes.version(s, "v1")
    open_page(probes, f=[a, s], init=random_at("low"))
    warned(probes.page, 0)
    done(probes.page, s, 0)
    # Kept: the element the page rendered, with the response's `data-lf-at`.
    kept = probes.page.evaluate("(key) => lf.W(key).querySelector(':scope > .n').textContent", s)
    kept_at = at_of(probes.page, s)
    # Made in between, and changing what s shows: the first stream doesn't subscribe s.
    probes.version(s, "v2")
    probes.publish(s)
    found = opened(probes.page, 2, timeout=T_MS)
    shows(probes.page, s, "2")
    found = streams(probes.page)

    assert kept == "0"
    assert since_of(found[1]) == min(kept_at, last_id_before(probes.page, 1))
    assert refs_of(found[1]) == [ref(a), ref(s)]


@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.required("skipped ref comes back")
@pytest.mark.parametrize(("end", "streams_back"), [("low", 11), ("high", 7)])
@pytest.mark.timeout(90)
def test_a_skipped_ref_that_always_comes_back(steady_probes: Probes, end: str, streams_back: int) -> None:
    probes = steady_probes
    s = probes.new(skips=[1])
    delays = retry_ms(end, streams_back)
    assert delays[-2:] == [RETRY_CAP_MS, RETRY_CAP_MS]
    open_page(probes, f=[s], init=random_at(end))

    for index, delay in enumerate(delays):
        warned(probes.page, index)
        fetched(probes.page, index)
        until_ended(probes.page, s, index + 1)
        probes.page.clock.run_for(round(delay) + PAST_MS)
        created(probes.page, index + 2)
    warned(probes.page, streams_back)
    found = streams(probes.page)
    backs = [request["done"] for request in requests(probes.page, s)]

    warnings = [json.loads(next(f for f in stream["frames"] if f["type"] == "warning")["data"]) for stream in found]
    assert warnings == [{"skipped_refs": [ref(s)]}] * (streams_back + 1)
    gaps = [later["created"] - back for back, later in zip(backs, found[1:], strict=False)]
    assert gaps == pytest.approx(delays, abs=CLOCK_SLACK_MS)
    assert "refresh-all" not in frame_types(found)


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_skipped_ref_comes_back_on_a_retry_after_a_failure(steady_probes: Probes) -> None:
    probes = steady_probes
    a, s = probes.new(), probes.new(skips=[1, 0], statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    open_page(probes, f=[a, s], init=random_at("low"))
    warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, s, 0)
    probes.page.clock.run_for(REFRESH_RETRY_MS[0] + JITTER_MS)
    back = done(probes.page, s, 1)
    probes.page.clock.run_for(FIRST_RETRY_MS[0] + PAST_MS)
    found = created(probes.page, 2)

    assert found[1]["created"] - back == pytest.approx(FIRST_RETRY_MS[0], abs=CLOCK_SLACK_MS)
    assert refs_of(found[1]) == [ref(a), ref(s)]


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_skipped_ref_found_gone_starts_no_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    s = probes.new(skips=[1], statuses=[HTTPStatus.FORBIDDEN])
    keys = over_budget(s)
    open_page(probes, f=keys, init=random_at("high"))
    assert len(refs_of(streams(probes.page)[0])) < len(keys)
    warned(probes.page, 0)
    fetched(probes.page, 0)
    probes.page.wait_for_function("(key) => !lf.W(key)", arg=s, timeout=SCRIPT_MS)
    # The removal hands the stream over at once; nothing else does.
    probes.page.clock.run_for(100)
    opened(probes.page, 2)
    quiet(probes.page, FIRST_RETRY_MS[1] + PAST_MS)

    assert len(streams(probes.page)) == len(["the first", "the removal's"])


@pytest.mark.spec(UNSUBSCRIBED)
def test_the_came_back_count_resets_on_a_stream_that_ends_without_one(steady_probes: Probes) -> None:
    probes = steady_probes
    # Skipped by the first, second and fourth connect; the third subscribes it.
    s, x = probes.new(skips=[1, 1, 0, 1]), probes.new()
    open_page(probes, f=[s], init=random_at("low"))
    backs = []
    for index, delay in enumerate(retry_ms("low", 2)):
        warned(probes.page, index)
        fetched(probes.page, index)
        backs.append(done(probes.page, s, index))
        probes.page.clock.run_for(round(delay) + PAST_MS)
        created(probes.page, index + 2)
    opened(probes.page, 3)
    # A change ends the third stream, on which nothing came back.
    insert(probes.page, render_probe(probes.page, x))
    probes.page.clock.run_for(100)
    warned(probes.page, 3)
    fetched(probes.page, 3)
    backs.append(done(probes.page, s, 2))
    probes.page.clock.run_for(FIRST_RETRY_MS[0] + PAST_MS)
    found = created(probes.page, 5)

    assert "warning" not in {frame["type"] for frame in found[2]["frames"]}
    gaps = [found[index]["created"] - back for index, back in zip([1, 2, 4], backs, strict=True)]
    assert gaps == pytest.approx([*retry_ms("low", 2), FIRST_RETRY_MS[0]], abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
def test_two_refs_coming_back_on_one_stream_count_it_once(steady_probes: Probes) -> None:
    probes = steady_probes
    s, t = probes.new(skips=[1, 1, 0]), probes.new(skips=[1, 1, 0])
    open_page(probes, f=[s, t], init=random_at("low"))
    firsts = []
    for index, delay in enumerate(retry_ms("low", 2)):
        warned(probes.page, index)
        fetched(probes.page, index)
        firsts.append(min(done(probes.page, s, index), done(probes.page, t, index)))
        probes.page.clock.run_for(round(delay) + PAST_MS)
        created(probes.page, index + 2)
    found = streams(probes.page)

    assert [warned(probes.page, index)["data"] for index in (0, 1)] == [{"skipped_refs": [ref(s), ref(t)]}] * 2
    gaps = [later["created"] - first for first, later in zip(firsts, found[1:], strict=False)]
    assert gaps == pytest.approx(retry_ms("low", 2), abs=CLOCK_SLACK_MS)


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_a_stream_that_opens_while_no_element_is_new_cancels_the_came_back_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    s, x = probes.new(skips=[1, 0]), probes.new()
    open_page(probes, f=[s], init=random_at("high"))
    warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, s, 0)
    # A change before the came-back handover: its stream subscribes s, and no element is new.
    insert(probes.page, render_probe(probes.page, x))
    probes.page.clock.run_for(100)
    found = opened(probes.page, 2)
    assert refs_of(found[1]) == [ref(s), ref(x)]
    quiet(probes.page, FIRST_RETRY_MS[1] + PAST_MS)

    assert len(streams(probes.page)) == len(["the first", "the change's"])


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_a_reconnect_that_opens_while_an_element_is_new_keeps_the_came_back_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    s = probes.new()
    # s comes back on the first connect; EventSource's own reconnect opens while its
    # swapped-in element is still new.
    Answers(probes.page, skipping_once(s))
    open_page(probes, f=[s], init=random_at("high"))
    fetched(probes.page, 0)
    back = done(probes.page, s, 0)
    probes.page.wait_for_function("() => lf.streams[0].frames.some((f) => f.type === 'heartbeat')", timeout=SCRIPT_MS)
    probes.page.clock.run_for(FIRST_RETRY_MS[1] + PAST_MS)
    found = created(probes.page, 2)

    assert found[1]["created"] - back == pytest.approx(between(*FIRST_RETRY_MS, "high"), abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
def test_the_came_back_count_is_per_stream_not_per_ref(steady_probes: Probes) -> None:
    probes = steady_probes
    s, t = probes.new(skips=[1, 0]), probes.new(skips=[1, 0])
    # At the top: s's came-back handover can't run before the change hands over.
    open_page(probes, f=[s], init=random_at("high"))
    warned(probes.page, 0)
    fetched(probes.page, 0)
    done(probes.page, s, 0)
    # s came back on the first stream; a change brings t, which comes back on the next.
    insert(probes.page, render_probe(probes.page, t))
    probes.page.clock.run_for(100)
    opened(probes.page, 2)
    warned(probes.page, 1)
    fetched(probes.page, 1)
    back = done(probes.page, t, 0)
    second = retry_ms("high", 2)[1]
    probes.page.clock.run_for(round(second) + PAST_MS)
    found = created(probes.page, 3)

    assert found[2]["created"] - back == pytest.approx(second, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_reconnect_that_subscribes_a_skipped_ref_forgets_it(steady_probes: Probes) -> None:
    probes = steady_probes
    s = probes.new()
    # The first connect skips s; EventSource's own retry reaches the worker, which subscribes it.
    Answers(probes.page, first_frame_only(10, {"skipped_refs": [ref(s)]}))
    open_page(probes, f=[s], init=random_at("low"))
    probes.page.wait_for_function(
        "() => lf.streams[0].frames.filter((f) => f.type === 'heartbeat').length >= 2", timeout=SCRIPT_MS
    )
    probes.publish(s)
    fetched(probes.page, 0)
    done(probes.page, s, 0)
    quiet(probes.page, FIRST_RETRY_MS[1] + PAST_MS)

    assert len(streams(probes.page)) == 1


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_reconnect_on_which_nothing_came_back_resets_the_count(steady_probes: Probes) -> None:
    probes = steady_probes
    # Not skipped by the reconnect; skipped by the came-back handover's stream.
    s = probes.new(skips=[0, 1, 0])
    Answers(probes.page, skipping_once(s))
    open_page(probes, f=[s], init=random_at("high"))
    fetched(probes.page, 0)
    done(probes.page, s, 0)
    probes.page.wait_for_function("() => lf.streams[0].frames.some((f) => f.type === 'heartbeat')", timeout=SCRIPT_MS)
    # The came-back handover closes the reconnect, on which nothing came back.
    probes.page.clock.run_for(FIRST_RETRY_MS[1] + PAST_MS)
    created(probes.page, 2)
    warned(probes.page, 1)
    fetched(probes.page, 1)
    back = done(probes.page, s, 1)
    first, second = retry_ms("high", 2)
    probes.page.clock.run_for(round(second) + PAST_MS)
    found = created(probes.page, 3)

    assert found[2]["created"] - back == pytest.approx(first, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_skipped_ref_coming_back_while_a_handover_connects_counts_on_the_old_stream(steady_probes: Probes) -> None:
    probes = steady_probes
    # Its first fetch answers 1.5 s late, while a change's handover connects.
    s, x = probes.new(skips=[1, 1, 0], delays=[1500, 0]), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[s], init=random_at("low"))
    warned(probes.page, 0)
    fetched(probes.page, 0)
    until_sent(probes.page, s, 1)
    held.holding = True
    insert(probes.page, render_probe(probes.page, x))
    probes.page.clock.run_for(100)
    held.wait()
    assert done(probes.page, s, 0) > streams(probes.page)[1]["created"]
    held.release()
    # The new stream skips s again, and it comes back there too: two consecutive streams.
    opened(probes.page, 2)
    warned(probes.page, 1)
    fetched(probes.page, 1)
    back = done(probes.page, s, 1)
    second = retry_ms("low", 2)[1]
    probes.page.clock.run_for(round(second) + PAST_MS)
    found = created(probes.page, 3)

    assert found[2]["created"] - back == pytest.approx(second, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_a_reopen_after_a_refusal_cancels_the_came_back_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    s = probes.new()
    # s comes back on the first connect; EventSource's own retry is refused, and the reopen,
    # about 1 s later, subscribes s while no element is new.
    Answers(probes.page, skipping_once(s), HTTPStatus.BAD_GATEWAY)
    open_page(probes, f=[s], init=BACK_HIGH)
    fetched(probes.page, 0)
    done(probes.page, s, 0)
    probes.page.wait_for_function("() => lf.streams[0].refused !== null", timeout=SCRIPT_MS)
    probes.page.clock.run_for(FIRST_RETRY_MS[0] + PAST_MS)
    opened(probes.page, 2)
    quiet(probes.page, FIRST_RETRY_MS[1] + PAST_MS)

    assert len(streams(probes.page)) == len(["the refused", "the reopen"])
