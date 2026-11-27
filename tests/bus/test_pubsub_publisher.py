"""`PubSubBackend`'s publish against real servers, with each client library.

What a publish sends (docs/spec/wire-format.md#frames), on how many connections
(docs/spec/backends.md#the-two-backends), and its deadline when the bus fails
(docs/spec/backends.md#pubsubbackend-and-its-client-libraries); the fault rows of
docs/spec/acceptance.md#fault-injection that concern `refresh()`, at the bus tier.
"""

from __future__ import annotations

import gc
import hashlib
import logging
import os
import threading
import time
import uuid
import warnings
from collections import Counter
from contextlib import contextmanager
from http import HTTPStatus
from importlib import import_module
from typing import TYPE_CHECKING
from typing import Any

import pytest
import redis
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import conf
from django_live_fragments import refresh
from django_live_fragments.backends import get_backend
from tests.project.testapp.models import Note
from tests.project.testapp.topics import note_topic
from tests.pubsub_backends import FORCED

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from types import ModuleType

    from django.test import Client

    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.toxiproxy import Proxy

SECONDS = 5
PUBLISHED = "backends.md#pubsubbackend-and-its-client-libraries"
# Far from PUBLISH_TIMEOUT (2 s) as it stands, near the 25 s that redis-py's default retries take.
WITHIN_THE_DEADLINE = 5.0


@pytest.fixture(params=["redis", "valkey"])
def library(request: pytest.FixtureRequest) -> str:
    """The client library the backend is forced to; each test runs once per library."""
    name: str = request.param
    return name


@pytest.fixture
def client_module(library: str) -> ModuleType:
    return import_module(library)


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself, for what the test observes."""
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def build(library: str) -> Callable[[str], PubSubBackend]:
    """Builds the backend for `library` on a URL, as `get_backend()` does from the settings."""

    def built(url: str) -> PubSubBackend:
        with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": url}):
            backend: PubSubBackend = import_string(FORCED[library])()
        return backend

    return built


def hashed(topic: str) -> str:
    return hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]


def a_topic() -> str:
    # Not ASCII, so the hash shows the encoding.
    return f"räum:{uuid.uuid4().hex}"


@contextmanager
def subscribed(direct: redis.Redis, *topics: str) -> Iterator[Any]:
    """A subscription to the channels of `topics`, once the server has confirmed each."""
    with direct.pubsub() as subscription:  # type: ignore[no-untyped-call]
        subscription.subscribe(*(f"lf:{hashed(topic)}" for topic in topics))
        for _ in topics:
            confirmation = subscription.get_message(timeout=SECONDS)
            assert confirmation is not None
            assert confirmation["type"] == "subscribe"
        yield subscription


def messages(subscription: Any, count: int, timeout: float = SECONDS) -> list[dict[str, Any]]:
    """The next `count` messages, or as many as arrive within `timeout`."""
    received: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    while len(received) < count and (left := deadline - time.monotonic()) > 0:
        message = subscription.get_message(timeout=left)
        if message is not None and message["type"] == "message":
            received.append(message)
    return received


def clients(direct: redis.Redis) -> set[int]:
    """The ids of the server's command connections, but for the test's own."""
    own = direct.client_id()
    return {int(entry["id"]) for entry in direct.client_list(_type="normal")} - {own}


def new_clients(direct: redis.Redis, before: set[int], *, expected: int) -> set[int]:
    """The connections opened since `before`, once `expected` of them are left: a closed
    connection leaves the list when the server has read its end."""
    deadline = time.monotonic() + SECONDS
    while len(opened := clients(direct) - before) != expected and time.monotonic() < deadline:
        time.sleep(0.05)
    return opened


def errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "django_live_fragments" and record.levelno == logging.ERROR
    ]


# --- What a publish sends ---


@pytest.mark.spec("wire-format.md#frames")
def test_a_publish_stores_its_time_and_publishes_on_the_hashed_channel(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    topic = a_topic()
    key = f"lf:last:{hashed(topic)}"

    with subscribed(direct, topic) as subscription:
        before = int(time.time() * 1000)
        backend.publish(topic)
        after = int(time.time() * 1000)
        (message,) = messages(subscription, 1)

    assert message["channel"] == f"lf:{hashed(topic)}".encode()
    assert before <= int(message["data"]) <= after
    assert direct.get(key) == message["data"]
    assert int(conf.LAST_PUBLISHED_TTL) - 10 <= direct.ttl(key) <= int(conf.LAST_PUBLISHED_TTL)


@pytest.mark.spec("wire-format.md#frames")
def test_the_set_comes_before_the_publish_in_one_transaction(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    topic = a_topic()
    seen: list[str] = []

    # The server keeps what it shows a monitor until the monitor reads it.
    with redis.Redis.from_url(bus_url, socket_timeout=SECONDS).monitor() as monitor:  # type: ignore[no-untyped-call]
        backend.publish(topic)
        while not (seen and seen[-1] == "EXEC" and any(c.startswith("PUBLISH") for c in seen)):
            command = monitor.next_command()["command"]
            if hashed(topic) in command or command in {"MULTI", "EXEC"}:
                seen.append(command)

    multi, stored, published, executed = seen
    ms = published.rpartition(" ")[2]
    assert (multi, executed) == ("MULTI", "EXEC")
    assert stored == f"SET lf:last:{hashed(topic)} {ms} EX {int(conf.LAST_PUBLISHED_TTL)}"
    assert published == f"PUBLISH lf:{hashed(topic)} {ms}"


@pytest.mark.django_db
@pytest.mark.spec("backends.md#what-the-bus-and-the-database-must-provide")
def test_a_full_bus_publishes_nothing(
    direct: redis.Redis,
    library: str,
    bus_url: str,
    caplog: pytest.LogCaptureFixture,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    topic = a_topic()
    policy = str(direct.config_get("maxmemory-policy")["maxmemory-policy"])
    limit = str(direct.config_get("maxmemory")["maxmemory"])
    try:
        with (
            subscribed(direct, topic) as subscription,
            override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": bus_url}),
        ):
            # The publisher's connection opens while the bus has memory: a full bus refuses
            # only commands that store, so what the test sees is the transaction's refusal.
            get_backend().publish(a_topic())
            # Any memory in use is over a limit of one byte, so every write is refused.
            direct.config_set("maxmemory-policy", "noeviction")
            direct.config_set("maxmemory", 1)
            with pytest.raises(redis.exceptions.OutOfMemoryError):
                direct.set(f"lf-test-full:{uuid.uuid4().hex}", "x")

            with django_capture_on_commit_callbacks(execute=True):
                refresh(topic)

            assert messages(subscription, 1, timeout=1) == []
            assert direct.get(f"lf:last:{hashed(topic)}") is None
    finally:
        direct.config_set("maxmemory", limit)
        direct.config_set("maxmemory-policy", policy)

    assert errors(caplog) == [f"refresh({topic!r}) was not published"]


# --- On how many connections ---


@pytest.mark.spec("backends.md#the-two-backends")
def test_a_process_publishes_on_one_connection(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    gc.collect()  # so no earlier test's connection closes while this one counts
    before = clients(direct)

    for _ in range(5):
        backend.publish(a_topic())

    assert len(new_clients(direct, before, expected=1)) == 1


@pytest.mark.spec("backends.md#the-two-backends")
def test_a_forked_child_publishes_on_its_own_connection(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    topic = a_topic()
    gc.collect()
    before = clients(direct)
    backend.publish(topic)
    (parents,) = new_clients(direct, before, expected=1)
    published, go = os.pipe(), os.pipe()

    with warnings.catch_warnings():
        # The test process may have threads; the child only publishes and exits.
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:  # pragma: no cover - the child
        try:
            backend.publish(topic)
            os.write(published[1], b"ok")
        except BaseException:  # noqa: BLE001
            os.write(published[1], b"failed")
        finally:
            os.read(go[0], 1)
            os._exit(0)
    try:
        assert os.read(published[0], 16) == b"ok"
        during = new_clients(direct, before, expected=2)
    finally:
        os.write(go[1], b"x")
        os.waitpid(pid, 0)
        for fd in (*published, *go):
            os.close(fd)

    # The child opened its own connection, and left the parent's open...
    assert parents in during
    (_,) = during - {parents}
    # ...which the parent's next publish uses, once the child's has closed.
    with subscribed(direct, topic) as subscription:
        backend.publish(topic)
        assert len(messages(subscription, 1)) == 1
    assert new_clients(direct, before, expected=1) == {parents}


@pytest.mark.spec("backends.md#interface")
def test_publishes_from_many_threads_all_arrive(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    topics = [a_topic() for _ in range(20)]
    start = threading.Barrier(len(topics))
    failures: list[BaseException] = []

    def publish(topic: str) -> None:
        start.wait()
        try:
            for _ in range(5):
                backend.publish(topic)
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    with subscribed(direct, *topics) as subscription:
        threads = [threading.Thread(target=publish, args=(topic,)) for topic in topics]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(SECONDS)
        received = messages(subscription, 5 * len(topics))

    assert failures == []
    assert Counter(message["channel"] for message in received) == {
        f"lf:{hashed(topic)}".encode(): 5 for topic in topics
    }


# --- The deadline, and the one resend ---


@pytest.mark.spec(PUBLISHED)
def test_a_connection_the_server_closed_is_sent_once_more(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    # What a server's `timeout`, or a proxy, does to a command connection that idles.
    backend = build(bus_url)
    topic = a_topic()
    gc.collect()
    before = clients(direct)
    backend.publish(topic)
    (pooled,) = new_clients(direct, before, expected=1)
    direct.client_kill_filter(_id=str(pooled))

    with subscribed(direct, topic) as subscription:
        backend.publish(topic)
        assert len(messages(subscription, 1)) == 1


@pytest.mark.spec(PUBLISHED)
def test_a_path_that_resets_fails_after_one_resend(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[str], PubSubBackend],
    client_module: ModuleType,
    bus_url: str,
    bus_proxy: Proxy,
) -> None:
    # A deadline far from the right answer: resending until it passes would take 10 s.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 10.0)
    backend = build(bus_proxy.url_for(bus_url))
    bus_proxy.reset()

    started = time.monotonic()
    with pytest.raises(client_module.ConnectionError):
        backend.publish(a_topic())

    assert time.monotonic() - started < WITHIN_THE_DEADLINE


@pytest.mark.spec(PUBLISHED)
@pytest.mark.parametrize("pooled", [False, True], ids=["new-connection", "pooled-connection"])
def test_a_stalled_bus_fails_a_publish_at_the_deadline(
    build: Callable[[str], PubSubBackend],
    client_module: ModuleType,
    bus_url: str,
    bus_proxy: Proxy,
    *,
    pooled: bool,
) -> None:
    # An option in the URL's query string wins over the client's own keyword arguments.
    backend = build(bus_proxy.url_for(bus_url) + "?socket_timeout=30&socket_connect_timeout=30")
    if pooled:
        backend.publish(a_topic())
    bus_proxy.stall()

    started = time.monotonic()
    with pytest.raises(client_module.TimeoutError):
        backend.publish(a_topic())

    assert time.monotonic() - started < WITHIN_THE_DEADLINE


@pytest.mark.spec(PUBLISHED)
def test_the_deadline_covers_the_connect_and_the_reply(
    build: Callable[[str], PubSubBackend], client_module: ModuleType, bus_url: str, bus_proxy: Proxy
) -> None:
    # Every reply held 0.8 s: each wait is well within PUBLISH_TIMEOUT (2 s), but a new
    # connection's handshake (at least one round trip in either library) and the reply
    # together are not, so the reply's wait ends where the time does.
    backend = build(bus_proxy.url_for(bus_url))
    bus_proxy.latency(800)

    with pytest.raises(client_module.TimeoutError):
        backend.publish(a_topic())


@pytest.mark.spec(PUBLISHED)
def test_each_reply_waits_only_the_time_left(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[str], PubSubBackend],
    client_module: ModuleType,
    bus_url: str,
    bus_proxy: Proxy,
) -> None:
    # A pooled connection, so no handshake. The transaction's four replies (`+OK`,
    # `+QUEUED`, `+QUEUED`, then `EXEC`'s) arrive in 5-byte pieces 1.2 s apart, against a
    # deadline of 4 s. Each piece alone is within it, so a wait bounded once, at the send,
    # takes about 8 s; one that checks the deadline before each reply but keeps the send's
    # socket timeout fails at about 6 s; the time left before each reply ends it at 4 s.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 4.0)
    backend = build(bus_proxy.url_for(bus_url))
    backend.publish(a_topic())
    bus_proxy.slice(5, 1200)

    started = time.monotonic()
    with pytest.raises(client_module.TimeoutError):
        backend.publish(a_topic())

    assert time.monotonic() - started < WITHIN_THE_DEADLINE


# --- The fault rows, through a request ---


@pytest.fixture
def rename(
    client: Client,
    library: str,
    bus_url: str,
    bus_proxy: Proxy,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> Callable[[Note], int]:
    """Posts to the test project's view that renames a note and calls `refresh()` once,
    publishing through the proxy; returns the status, once the publish has run."""

    def post(note: Note) -> int:
        settings = {"BACKEND": FORCED[library], "BACKEND_URL": bus_proxy.url_for(bus_url)}
        with override_settings(LIVE_FRAGMENTS=settings), django_capture_on_commit_callbacks(execute=True):
            response = client.post(f"/notes/{note.pk}/rename/", {"title": "after"})
        return response.status_code

    return post


def recovers(rename: Callable[[Note], int], direct: redis.Redis, bus_proxy: Proxy, note: Note) -> bool:
    """Whether, once the proxy heals, the same backend's next publish arrives: what makes the
    failure before it the bus's, and not a publish that never tried."""
    bus_proxy.heal()
    with subscribed(direct, note_topic(note.pk)) as subscription:
        rename(note)
        return len(messages(subscription, 1)) == 1


@pytest.mark.django_db
@pytest.mark.spec("publishing.md#refreshtopic-str-using-str--none--none---none")
@pytest.mark.parametrize("fault", ["down", "reset"], ids=["unreachable-for-everyone", "unreachable-for-the-publisher"])
def test_a_request_meeting_an_unreachable_bus_succeeds_and_logs(
    rename: Callable[[Note], int],
    direct: redis.Redis,
    bus_proxy: Proxy,
    caplog: pytest.LogCaptureFixture,
    fault: str,
) -> None:
    # "Bus unreachable for everyone" and "for the publisher only" look the same from the
    # publisher; the listeners' refresh-all, which tells them apart, has its own tests.
    note = Note.objects.create(title="before")
    getattr(bus_proxy, fault)()

    assert rename(note) == HTTPStatus.OK
    assert errors(caplog) == [f"refresh({note_topic(note.pk)!r}) was not published"]
    assert recovers(rename, direct, bus_proxy, note)
    assert len(errors(caplog)) == 1


@pytest.mark.django_db
@pytest.mark.spec(PUBLISHED)
def test_a_request_meeting_a_stalled_bus_returns_within_the_deadline(
    rename: Callable[[Note], int], direct: redis.Redis, bus_proxy: Proxy, caplog: pytest.LogCaptureFixture
) -> None:
    note = Note.objects.create(title="before")
    bus_proxy.stall()

    started = time.monotonic()
    status = rename(note)

    assert status == HTTPStatus.OK
    assert time.monotonic() - started < WITHIN_THE_DEADLINE
    assert errors(caplog) == [f"refresh({note_topic(note.pk)!r}) was not published"]
    assert recovers(rename, direct, bus_proxy, note)
    assert len(errors(caplog)) == 1
