"""The limits on the connect path: at most `MAX_REFS` refs subscribed, and `dropped`.

See docs/spec/stream.md#limits-on-the-connect-path, docs/spec/wire-format.md#frames and
docs/spec/security.md#attacks-and-expected-results. The fragments touch no database.
"""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.test import AsyncClient
from django.test import override_settings

from django_live_fragments import LiveFragment
from django_live_fragments import conf
from django_live_fragments.backends import get_backend
from tests.backends import TrackingBackend
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from tests.sse import Frame

LIMITS = "stream.md#limits-on-the-connect-path"
FRAMES = "wire-format.md#frames"
ATTACKS = "security.md#attacks-and-expected-results"

URL = "/_live/stream/"
LOGGER = "django_live_fragments"

# The `allowed()` calls and the `key_type` calls of `limits.denied`, one key per call.
allowed_calls: list[str] = []
key_type_calls: list[str] = []


class FragmentCodeError(Exception):
    """What a fragment's own code raises in these tests."""


def _raise(_: object) -> Any:
    msg = "the fragment's code failed"
    raise FragmentCodeError(msg)


def _deny(fragment: Any) -> bool:
    allowed_calls.append(fragment.key)
    return False


def _record_key(key: str) -> str:
    key_type_calls.append(key)
    return key


def define(
    name: str, *, allowed: Callable[[Any], bool] = lambda _: True, key_type: Callable[[str], object] = str
) -> None:
    """Register a fragment keyed by `key_type`, `str` unless given, whose one topic is `topic-<key>`."""
    attributes = {
        "name": name,
        "template": "unused.html",
        "key_type": staticmethod(key_type),
        "allowed": allowed,
        "refresh_on": lambda fragment: [topic(fragment.key)],
    }
    type(name.replace(".", "_"), (LiveFragment,), attributes)


def topic(key: object) -> str:
    return f"topic-{key}"


@pytest.fixture(autouse=True)
def fragments(registry: None) -> None:
    allowed_calls.clear()
    key_type_calls.clear()
    define("limits.item")
    define("limits.denied", allowed=_deny, key_type=_record_key)
    define("limits.raises", allowed=_raise)


@pytest.fixture(autouse=True)
def backend() -> Iterator[TrackingBackend]:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.TrackingBackend", "HEARTBEAT_SECONDS": 0.05}):
        built = get_backend()
        assert isinstance(built, TrackingBackend)
        yield built


def items(count: int, start: int = 0) -> list[str]:
    return [f"limits.item:{n}" for n in range(start, start + count)]


def query(refs: list[str], *extra: str) -> str:
    return "&".join([*(f"f={ref}" for ref in refs), f"since={now_ms()}", *extra])


async def open_stream(q: str) -> StreamReader:
    response = await AsyncClient().get(f"{URL}?{q}")
    assert response.status_code == HTTPStatus.OK, response.status_code
    return StreamReader(response)


async def read(q: str, count: int = 3) -> list[Frame]:
    """The first `count` frames of a stream, which is then left."""
    reader = await open_stream(q)
    try:
        return [await reader.frame() for _ in range(count)]
    finally:
        await reader.close()


async def next_of(reader: StreamReader, event: str) -> Frame:
    """The next frame of `event`, past any heartbeats."""
    for _ in range(50):
        frame = await reader.frame()
        if frame.event == event:
            return frame
        assert frame.event == "heartbeat", frame.raw
    msg = f"no {event} frame"
    raise AssertionError(msg)


def warning_of(frame: Frame) -> dict[str, Any]:
    assert frame.event == "warning", frame.raw
    assert frame.data is not None
    warning = json.loads(frame.data)
    assert isinstance(warning, dict)
    return warning


def warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == LOGGER and record.levelno == logging.WARNING]


def subscribed(backend: TrackingBackend) -> list[str]:
    (topics,) = backend.subscribed
    return topics


# ---- the ref cap ----


@pytest.mark.spec(LIMITS)
@pytest.mark.spec(ATTACKS)
@pytest.mark.required("over limit")
@pytest.mark.asyncio
async def test_over_max_refs_subscribes_the_first_and_warns(
    backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    refs = items(conf.MAX_REFS + 1)
    with caplog.at_level(logging.WARNING, LOGGER):
        reader = await open_stream(query(refs))
        try:
            frames = [await reader.frame() for _ in range(3)]
            # The ref over the cap first: only the last one subscribed may arrive.
            backend.publish(topic(conf.MAX_REFS))
            backend.publish(topic(conf.MAX_REFS - 1))
            live = await next_of(reader, "refresh")
        finally:
            await reader.close()

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "heartbeat"]
    assert warning_of(frames[1]) == {"dropped_refs": 1}
    assert subscribed(backend) == [topic(n) for n in range(conf.MAX_REFS)]
    assert live.data is not None
    assert json.loads(live.data) == [refs[conf.MAX_REFS - 1]]
    (line,) = warnings(caplog)
    assert f": 1 over MAX_REFS ({conf.MAX_REFS})" in line.getMessage()


@pytest.mark.spec(LIMITS)
@pytest.mark.asyncio
async def test_exactly_max_refs_is_within_the_cap(backend: TrackingBackend, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(items(conf.MAX_REFS)))

    assert [frame.event for frame in frames] == ["heartbeat", "heartbeat", "heartbeat"]
    assert subscribed(backend) == [topic(n) for n in range(conf.MAX_REFS)]
    assert warnings(caplog) == []


@pytest.mark.spec(LIMITS)
@pytest.mark.asyncio
async def test_duplicate_refs_count_once(backend: TrackingBackend, caplog: pytest.LogCaptureFixture) -> None:
    # Each ref twice in a row, so that the first MAX_REFS sent hold only half as many distinct ones.
    doubled = [ref for ref in items(conf.MAX_REFS) for _ in range(2)]
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(doubled))

    assert [frame.event for frame in frames] == ["heartbeat", "heartbeat", "heartbeat"]
    assert subscribed(backend) == [topic(n) for n in range(conf.MAX_REFS)]
    assert warnings(caplog) == []


@pytest.mark.spec(LIMITS)
@pytest.mark.asyncio
async def test_the_dropped_count_names_distinct_refs_over_the_cap(
    backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    over = items(30, start=conf.MAX_REFS)
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query([*items(conf.MAX_REFS), *over, *over]))

    assert warning_of(frames[1]) == {"dropped_refs": 30}
    assert subscribed(backend) == [topic(n) for n in range(conf.MAX_REFS)]
    (line,) = warnings(caplog)
    assert f": 30 over MAX_REFS ({conf.MAX_REFS})" in line.getMessage()


@pytest.mark.spec(LIMITS)
@pytest.mark.asyncio
async def test_the_cap_bounds_the_work_of_the_connect(backend: TrackingBackend) -> None:
    denied = [f"limits.denied:{n}" for n in range(conf.MAX_REFS + 1)]
    frames = await read(query(denied))

    # The ref over the cap is never built: neither its key_type nor its allowed() runs.
    within = [str(n) for n in range(conf.MAX_REFS)]
    assert key_type_calls == within
    assert allowed_calls == within
    assert warning_of(frames[1]) == {"dropped_refs": 1, "skipped_refs": denied[: conf.MAX_REFS]}
    assert subscribed(backend) == []


@pytest.mark.spec(FRAMES)
@pytest.mark.spec(LIMITS)
@pytest.mark.asyncio
async def test_the_warning_reports_dropped_failed_and_skipped_together(caplog: pytest.LogCaptureFixture) -> None:
    refs = ["limits.raises:1", "limits.denied:2", *items(conf.MAX_REFS - 2), "limits.item:over"]
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(refs), count=4)

    assert [frame.event for frame in frames] == ["heartbeat", "warning", "refresh", "heartbeat"]
    assert frames[1].data == json.dumps(
        {"dropped_refs": 1, "failed_refs": ["limits.raises:1"], "skipped_refs": ["limits.denied:2"]}
    )
    assert frames[2].data is not None
    assert sorted(json.loads(frames[2].data)) == ["limits.denied:2", "limits.raises:1"]
    assert len(warnings(caplog)) == 1


# ---- dropped ----


@pytest.mark.spec(LIMITS)
@pytest.mark.spec(ATTACKS)
@pytest.mark.parametrize(
    "dropped",
    [
        pytest.param("7", id="one digit"),
        pytest.param("37", id="two digits"),
        pytest.param("9" * 15, id="fifteen digits"),
    ],
)
@pytest.mark.asyncio
async def test_a_well_formed_dropped_is_logged_only(
    dropped: str, backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(items(2), f"dropped={dropped}"))

    # Exactly the frames of a connect without it: a forged number changes no frame.
    assert [frame.event for frame in frames] == ["heartbeat", "heartbeat", "heartbeat"]
    assert subscribed(backend) == [topic(0), topic(1)]
    (line,) = warnings(caplog)
    assert f"and {int(dropped)} the client left out" in line.getMessage()
    assert ": 0 over MAX_REFS" in line.getMessage()


@pytest.mark.spec(LIMITS)
@pytest.mark.asyncio
async def test_dropped_zero_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(items(2), "dropped=0"))

    assert [frame.event for frame in frames] == ["heartbeat", "heartbeat", "heartbeat"]
    assert warnings(caplog) == []


MALFORMED = [
    pytest.param("٣", id="non-ASCII digit"),
    pytest.param("-1", id="negative"),
    pytest.param("1.5", id="decimal"),
    pytest.param("", id="empty"),
    pytest.param("%207", id="leading space"),
    pytest.param("7%20", id="trailing space"),
    pytest.param("abc", id="letters"),
    pytest.param("1" * 16, id="sixteen digits"),
]


@pytest.mark.spec(LIMITS)
@pytest.mark.spec(ATTACKS)
@pytest.mark.parametrize("dropped", MALFORMED)
@pytest.mark.asyncio
async def test_a_malformed_dropped_is_ignored(
    dropped: str, backend: TrackingBackend, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(items(2), f"dropped={dropped}"))

    assert [frame.event for frame in frames] == ["heartbeat", "heartbeat", "heartbeat"]
    assert subscribed(backend) == [topic(0), topic(1)]
    assert warnings(caplog) == []


@pytest.mark.spec(LIMITS)
@pytest.mark.spec(ATTACKS)
@pytest.mark.parametrize("dropped", MALFORMED)
@pytest.mark.asyncio
async def test_a_malformed_dropped_over_the_cap_counts_as_none(dropped: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(items(conf.MAX_REFS + 1), f"dropped={dropped}"))

    assert warning_of(frames[1]) == {"dropped_refs": 1}
    (line,) = warnings(caplog)
    assert "and 0 the client left out" in line.getMessage()


@pytest.mark.spec(LIMITS)
@pytest.mark.asyncio
async def test_over_the_cap_and_dropped_share_one_line(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, LOGGER):
        frames = await read(query(items(conf.MAX_REFS + 1), "dropped=5"))

    # The refs the client left out are only logged; the frame counts those over the cap.
    assert warning_of(frames[1]) == {"dropped_refs": 1}
    (line,) = warnings(caplog)
    assert f": 1 over MAX_REFS ({conf.MAX_REFS})" in line.getMessage()
    assert "and 5 the client left out" in line.getMessage()
