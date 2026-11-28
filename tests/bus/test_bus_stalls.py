"""One worker's bus connection stalled, against the test project served by two workers.

The required test `stalled listener`, and the fault rows "Stall the bus connection for 60 s"
and "Bus connection stalled while a stream connects" (docs/spec/acceptance.md#fault-injection)
for what the server alone shows; the same rows run under the oracle once the client can
verify. A stalled proxy accepts connections and passes nothing either way; healing it
closes every connection through it.
"""

from __future__ import annotations

import json
import time
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from django_live_fragments import conf
from tests.sse import HttpStream
from tests.sse import now_ms
from tests.workers import FRAME_SECONDS
from tests.workers import create_note
from tests.workers import next_event
from tests.workers import open_stream
from tests.workers import rename
from tests.workers import reopen
from tests.workers import serve_options

if TYPE_CHECKING:
    from tests.sse import Frame
    from tests.workers import Worker

SECONDS = 5
HEARTBEAT = 1
# The listener notices a stall within two LIVENESS_INTERVALs, and is back at most
# RECONNECT_BACKOFF's cap plus PUBLISH_TIMEOUT, plus one connect, after the bus is
# (docs/spec/backends.md#the-two-backends).
BACK_SECONDS = 20
NOTICED_SECONDS = 2 * conf.LIVENESS_INTERVAL
STALL_SECONDS = 60


@pytest.fixture
def worker_options() -> list[str]:
    # A heartbeat every second: the ids a stream sends while nothing reaches it.
    return serve_options(settings={"HEARTBEAT_SECONDS": HEARTBEAT})


def refs(data: str | None) -> list[str]:
    loaded: list[str] = json.loads(data or "")
    return loaded


def frames_for(stream: HttpStream, seconds: float) -> list[Frame]:
    """Every frame for `seconds`; a stream whose heartbeats stop fails it."""
    frames = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        frames.append(stream.frame(within=FRAME_SECONDS))
    return frames


@pytest.mark.spec("wire-format.md#time")
@pytest.mark.required("stalled listener")
@pytest.mark.timeout(60)
def test_a_stalled_listeners_ids_stop_and_a_dropped_stream_catches_up_on_the_other_worker(
    workers: tuple[Worker, Worker],
) -> None:
    a, b = workers
    assert a.proxy is not None
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    stream = open_stream(a, ref)
    try:
        stalled = now_ms()
        a.proxy.stall()
        rename(b, pk)
        # Past CATCH_UP_MARGIN after the publish: ids that kept up with the clock would
        # leave it out of the catch-up.
        frames = frames_for(stream, conf.CATCH_UP_MARGIN + 2)
    finally:
        stream.close()

    assert [frame.event for frame in frames] == ["heartbeat"] * len(frames)
    ids = [int(frame.id or 0) for frame in frames]
    assert max(ids) <= stalled
    with reopen(b, ref, ids[-1], within=SECONDS) as again:
        frame = next_event(again)
    assert (frame.event, refs(frame.data)) == ("refresh", [ref])


@pytest.mark.spec("backends.md#the-two-backends")
@pytest.mark.timeout(180)
def test_a_60_s_stall_keeps_heartbeats_stops_ids_then_sends_refresh_all(workers: tuple[Worker, Worker]) -> None:
    a, b = workers
    assert a.proxy is not None
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    with open_stream(a, ref) as stream:
        stalled = now_ms()
        a.proxy.stall()
        frames = frames_for(stream, STALL_SECONDS)
        # Healing the proxy closes every connection through it, so only a loss logged before
        # the heal is one the listener noticed.
        logged = "".join(a.logged)
        healed = now_ms()
        a.proxy.heal()

        back = next_event(stream, within=BACK_SECONDS)
        rename(b, pk)
        frame = next_event(stream)

    # Longer than the client libraries' default socket_timeout and than LIVENESS_INTERVAL:
    # the stream stays open, and claims nothing past the stall.
    assert [frame.event for frame in frames] == ["heartbeat"] * len(frames)
    assert len(frames) > STALL_SECONDS / HEARTBEAT / 2
    assert max(int(frame.id or 0) for frame in frames) <= stalled
    assert logged.count("The bus listener lost its connection") == 1
    assert back.event == "refresh-all"
    assert int(back.id or 0) >= healed
    assert (frame.event, refs(frame.data)) == ("refresh", [ref])


@pytest.mark.spec("stream.md#the-stream-view")
@pytest.mark.timeout(90)
def test_a_stream_connecting_through_a_stall_gets_503_then_connects_once_healed(
    workers: tuple[Worker, Worker],
) -> None:
    a, b = workers
    assert a.proxy is not None
    pk = create_note(a)
    ref = f"testapp.note:{pk}"
    a.proxy.stall()

    started = time.monotonic()
    refused = HttpStream(f"{a.url}/_live/stream/?f={ref}&since={now_ms()}", within=2 * conf.CONNECT_TIMEOUT)
    took = time.monotonic() - started
    refused.close()
    a.proxy.heal()

    assert refused.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert took < conf.CONNECT_TIMEOUT + 3
    # The client reopens with its backoff: once the listener is back, the stream delivers.
    with reopen(a, ref, now_ms(), within=NOTICED_SECONDS + BACK_SECONDS) as again:
        rename(b, pk)
        frame = next_event(again)
        if frame.event == "refresh-all":
            # The gap the listener recorded on reconnecting, later than this `since`.
            frame = next_event(again)
    assert (frame.event, refs(frame.data)) == ("refresh", [ref])
