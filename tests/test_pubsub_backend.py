"""`PubSubBackend` without a bus: the client library it picks, and the URLs it takes.

See docs/spec/backends.md#pubsubbackend-and-its-client-libraries. What it sends is in
tests/bus/test_pubsub_publisher.py.
"""

import asyncio
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from importlib.metadata import distribution
from typing import Any
from typing import SupportsIndex

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from django_live_fragments import conf
from django_live_fragments.backends import pubsub
from django_live_fragments.backends.pubsub import PubSubBackend
from django_live_fragments.backends.pubsub import _Listener
from tests.pubsub_backends import RedisPubSubBackend
from tests.pubsub_backends import ValkeyPubSubBackend

pytestmark = pytest.mark.spec("backends.md#pubsubbackend-and-its-client-libraries")

LIBRARIES = ["valkey", "redis"]


def _missing(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    # A None in sys.modules makes `import name` raise ImportError, as for a library not installed.
    for name in names:
        for module in [m for m in sys.modules if m == name or m.startswith(f"{name}.")]:
            monkeypatch.delitem(sys.modules, module)
        monkeypatch.setitem(sys.modules, name, None)


def _built(cls: type[PubSubBackend] = PubSubBackend, url: str = "valkey://bus:6379/0") -> PubSubBackend:
    with override_settings(LIVE_FRAGMENTS={"BACKEND_URL": url}):
        return cls()


def _library(backend: PubSubBackend) -> str:
    return str(backend._library.__name__)  # noqa: SLF001


def _connection(backend: PubSubBackend) -> Any:
    """A connection as the publisher would open it, not yet connected."""
    return backend._new_connection()  # noqa: SLF001


# --- Picking the client ---


def test_valkey_is_picked_when_both_are_installed() -> None:
    assert PubSubBackend.client_library is None
    assert _library(_built()) == "valkey"


def test_redis_is_picked_when_valkey_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _missing(monkeypatch, "valkey")

    assert _library(_built()) == "redis"


def test_no_library_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    _missing(monkeypatch, "valkey", "redis")

    with pytest.raises(ImproperlyConfigured, match=r"django-htmx-live-fragments\[valkey\]"):
        _built()


@pytest.mark.parametrize(("cls", "library"), [(RedisPubSubBackend, "redis"), (ValkeyPubSubBackend, "valkey")])
def test_a_subclass_forces_its_library(cls: type[PubSubBackend], library: str) -> None:
    assert _library(_built(cls)) == library


@pytest.mark.parametrize(("cls", "library"), [(RedisPubSubBackend, "redis"), (ValkeyPubSubBackend, "valkey")])
def test_a_forced_library_that_is_missing_names_its_extra(
    monkeypatch: pytest.MonkeyPatch, cls: type[PubSubBackend], library: str
) -> None:
    # The other library stays installed, and is not taken instead.
    _missing(monkeypatch, library)

    with pytest.raises(ImproperlyConfigured, match=rf"django-htmx-live-fragments\[{library}\]"):
        _built(cls)


@pytest.mark.parametrize("name", ["Valkey", "redis-py", "", "json"])
def test_an_unknown_client_library_is_refused(name: str) -> None:
    cls = type("OtherPubSubBackend", (PubSubBackend,), {"client_library": name})

    with pytest.raises(ImproperlyConfigured, match=r"^OtherPubSubBackend\.client_library"):
        _built(cls)


def test_importing_the_module_imports_no_client_library() -> None:
    code = (
        "import sys\n"
        "import django_live_fragments.backends.pubsub\n"
        "print(sorted(m for m in sys.modules if m.split('.')[0] in ('valkey', 'redis')))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603

    assert result.stdout.strip() == "[]"


# --- URLs ---


@pytest.mark.parametrize("library", LIBRARIES)
@pytest.mark.parametrize(
    ("url", "tls"),
    [
        ("valkey://bus.example:6390/2", False),
        ("redis://bus.example:6390/2", False),
        ("valkeys://bus.example:6390/2", True),
        ("rediss://bus.example:6390/2", True),
    ],
)
def test_each_scheme_is_rewritten_for_the_client(library: str, url: str, *, tls: bool) -> None:
    cls = ValkeyPubSubBackend if library == "valkey" else RedisPubSubBackend
    backend = _built(cls, url)
    connection = _connection(backend)
    ssl_connection = backend._library.SSLConnection  # noqa: SLF001

    assert (connection.host, connection.port, connection.db) == ("bus.example", 6390, 2)
    assert isinstance(connection, ssl_connection) is tls


@pytest.mark.parametrize("library", LIBRARIES)
def test_unix_urls_are_passed_on(library: str) -> None:
    cls = ValkeyPubSubBackend if library == "valkey" else RedisPubSubBackend
    backend = _built(cls, "unix:///run/valkey/valkey.sock?db=3")
    connection = _connection(backend)

    assert isinstance(connection, backend._library.UnixDomainSocketConnection)  # noqa: SLF001
    assert (connection.path, connection.db) == ("/run/valkey/valkey.sock", 3)


@pytest.mark.parametrize("library", LIBRARIES)
@pytest.mark.parametrize("url", ["http://bus:6379/0", "redis+sentinel://bus:26379/0", "bus:6379", "", "//bus:6379/0"])
def test_any_other_scheme_is_refused(library: str, url: str) -> None:
    cls = ValkeyPubSubBackend if library == "valkey" else RedisPubSubBackend

    with pytest.raises(ImproperlyConfigured, match=r"^LIVE_FRAGMENTS\['BACKEND_URL'\]") as raised:
        _built(cls, url)

    if url:
        assert url not in str(raised.value)


@pytest.mark.parametrize("library", LIBRARIES)
@pytest.mark.parametrize(
    ("url", "named"),
    [
        # A colon left out: no scheme at all, and the password still in the URL.
        ("rediss//:S3cret@bus:6380/0", "no scheme"),
        ("http://:S3cret@bus/0", "not http://"),
        # A `://` later in the URL marks no scheme.
        ("rediss//:S3cret@bus:6380/0?next=a://b", "no scheme"),
    ],
)
def test_a_refused_url_names_its_scheme_and_not_its_password(library: str, url: str, named: str) -> None:
    cls = ValkeyPubSubBackend if library == "valkey" else RedisPubSubBackend

    with pytest.raises(ImproperlyConfigured, match=r"^LIVE_FRAGMENTS\['BACKEND_URL'\]") as raised:
        _built(cls, url)

    assert "S3cret" not in str(raised.value)
    assert named in str(raised.value)


# --- The deadline and the resend, against a server that misbehaves on purpose ---


class FakeBus:
    """A local server that accepts every connection; `behaviour(n, connection)` decides
    what the n-th one gets. It never answers a command."""

    def __init__(self, behaviour: Callable[[int, socket.socket], None]) -> None:
        self.behaviour = behaviour
        self.accepted = 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.connections: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.accepted += 1
            self.connections.append(connection)
            threading.Thread(target=self.behaviour, args=(self.accepted, connection), daemon=True).start()

    def close(self) -> None:
        self.listener.close()
        for connection in self.connections:
            connection.close()


@pytest.fixture
def fake_bus() -> Iterator[Callable[[Callable[[int, socket.socket], None]], FakeBus]]:
    started: list[FakeBus] = []

    def start(behaviour: Callable[[int, socket.socket], None]) -> FakeBus:
        started.append(FakeBus(behaviour))
        return started[-1]

    yield start
    for bus in started:
        bus.close()


# A publish's first connection and the one it resends on.
SENT_AND_RESENT = 2


def _forced(library: str) -> type[PubSubBackend]:
    return ValkeyPubSubBackend if library == "valkey" else RedisPubSubBackend


def _silent(_: int, connection: socket.socket) -> None:
    connection.recv(65536)


def _close_on_first_data(_: int, connection: socket.socket) -> None:
    connection.recv(65536)
    connection.close()


@pytest.mark.parametrize("library", LIBRARIES)
def test_a_connection_error_is_sent_once_more_and_no_more(
    fake_bus: Callable[[Callable[[int, socket.socket], None]], FakeBus], library: str
) -> None:
    bus = fake_bus(_close_on_first_data)
    backend = _built(_forced(library), f"redis://127.0.0.1:{bus.port}/0")

    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        backend.publish("topic")

    assert bus.accepted == SENT_AND_RESENT


@pytest.mark.timeout(20)
@pytest.mark.parametrize("library", LIBRARIES)
def test_the_resend_has_only_the_time_left(
    monkeypatch: pytest.MonkeyPatch,
    fake_bus: Callable[[Callable[[int, socket.socket], None]], FakeBus],
    library: str,
) -> None:
    # The first connection fails late, 3.5 s into a 4 s deadline; the second never
    # answers, so it waits out what is left. Given a deadline of its own, it would take 7.5 s.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 4.0)

    def late_close_then_silence(n: int, connection: socket.socket) -> None:
        connection.recv(65536)
        if n == 1:
            time.sleep(3.5)
            connection.close()

    bus = fake_bus(late_close_then_silence)
    backend = _built(_forced(library), f"redis://127.0.0.1:{bus.port}/0")

    started = time.monotonic()
    with pytest.raises(backend._library.TimeoutError):  # noqa: SLF001
        backend.publish("topic")

    assert bus.accepted == SENT_AND_RESENT
    assert time.monotonic() - started < 6.0  # noqa: PLR2004 - the deadline, 4 s, and the 7.5 s of a fresh one


@pytest.mark.parametrize("library", LIBRARIES)
def test_a_url_option_brings_no_retries_back(monkeypatch: pytest.MonkeyPatch, library: str) -> None:
    # `retry_on_timeout` in the query string turns the library's retries back on for a
    # connection built without an explicit Retry: a connect that times out would be tried
    # again. The connect here times out as `sock.connect` does, at once.
    backend = _built(_forced(library), "redis://127.0.0.1:6379/0?retry_on_timeout=true")
    attempts: list[float] = []

    def timed_out(connection: Any) -> socket.socket:
        attempts.append(connection.socket_connect_timeout)
        msg = "timed out"
        raise TimeoutError(msg)

    monkeypatch.setattr(backend._connection_class, "_connect", timed_out)  # noqa: SLF001

    with pytest.raises(backend._library.TimeoutError):  # noqa: SLF001
        backend.publish("topic")

    assert len(attempts) == 1


@pytest.mark.timeout(20)
@pytest.mark.parametrize("library", LIBRARIES)
def test_the_resends_connect_has_only_the_time_left(
    monkeypatch: pytest.MonkeyPatch,
    fake_bus: Callable[[Callable[[int, socket.socket], None]], FakeBus],
    library: str,
) -> None:
    # As above, the first connection fails 3.5 s into a 4 s deadline. The resend's TCP
    # connect then never completes, as on a path that drops packets, and waits out its
    # connect timeout: what is left, or 4 s more if it had the whole deadline.
    monkeypatch.setattr(conf, "PUBLISH_TIMEOUT", 4.0)

    def late_close(n: int, connection: socket.socket) -> None:
        connection.recv(65536)
        time.sleep(3.5)
        connection.close()

    bus = fake_bus(late_close)
    backend = _built(_forced(library), f"redis://127.0.0.1:{bus.port}/0")
    connect = backend._connection_class._connect  # noqa: SLF001
    connects: list[float] = []

    def dropped_after_the_first(connection: Any) -> socket.socket:
        connects.append(connection.socket_connect_timeout)
        if len(connects) == 1:
            opened: socket.socket = connect(connection)
            return opened
        time.sleep(connection.socket_connect_timeout)
        msg = "timed out"
        raise TimeoutError(msg)

    monkeypatch.setattr(backend._connection_class, "_connect", dropped_after_the_first)  # noqa: SLF001

    started = time.monotonic()
    with pytest.raises(backend._library.TimeoutError):  # noqa: SLF001
        backend.publish("topic")

    assert len(connects) == SENT_AND_RESENT
    assert time.monotonic() - started < 6.0  # noqa: PLR2004 - the deadline, 4 s, and the 7.5 s of a whole one


class _SlowList(list[Any]):
    """The idle connections, slow to give one up: the window two threads would race in."""

    def pop(self, index: SupportsIndex = -1) -> Any:
        time.sleep(0.05)
        return super().pop(index)


@pytest.mark.spec("backends.md#interface")
@pytest.mark.parametrize("library", LIBRARIES)
def test_two_threads_never_take_the_same_idle_connection(monkeypatch: pytest.MonkeyPatch, library: str) -> None:
    backend = _built(_forced(library))
    publisher = backend._current_publisher()  # noqa: SLF001
    pooled = object()
    publisher.idle = _SlowList([pooled])
    taken: list[object] = []
    failures: list[BaseException] = []

    def send(connection: object, commands: object, deadline: float) -> object:
        taken.append(connection)
        time.sleep(0.1)
        return connection if connection is not None else object()

    monkeypatch.setattr(backend, "_send", send)
    start = threading.Barrier(2)

    def publish() -> None:
        start.wait()
        try:
            backend.publish("topic")
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    threads = [threading.Thread(target=publish) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    assert failures == []
    assert taken.count(pooled) == 1


@pytest.mark.parametrize("library", LIBRARIES)
@pytest.mark.asyncio
async def test_the_subscription_connection_has_no_timeout_and_no_retries(library: str) -> None:
    # Options in the query string win over keyword arguments in both libraries' from_url.
    # Nothing listens on port 1, so each connect fails at once, on a new PubSub.
    backend = _built(_forced(library), "redis://127.0.0.1:1/0?socket_timeout=5&retry_on_timeout=true")
    listener = _Listener(backend, asyncio.get_running_loop())
    await asyncio.sleep(0.1)
    listener.task.cancel()
    await asyncio.gather(listener.task, return_exceptions=True)

    connection = listener.pubsub.connection_pool.make_connection()

    assert isinstance(connection, backend._library.asyncio.Connection)  # noqa: SLF001
    assert connection.socket_timeout is None
    assert connection.retry._retries == 0  # noqa: SLF001


def test_the_extras_install_their_library() -> None:
    requires = distribution("django-htmx-live-fragments").requires or []

    assert {r for r in requires if "extra ==" in r} == {
        "valkey>=6.2; extra == 'valkey'",
        "redis>=8.1; extra == 'redis'",
    }


# --- Reconnecting (docs/spec/backends.md#the-two-backends) ---


@pytest.mark.spec("backends.md#the-two-backends")
def test_the_reconnect_bound_doubles_to_its_cap() -> None:
    bounds = [pubsub._reconnect_bound(attempt) for attempt in range(8)]  # noqa: SLF001

    # The first attempt at once; then from RECONNECT_BACKOFF's first value, doubling to its cap.
    assert bounds == [0, 0.5, 1, 2, 4, 5, 5, 5]
    # A day's outage is tens of thousands of attempts.
    assert pubsub._reconnect_bound(10_000) == conf.RECONNECT_BACKOFF[1]  # noqa: SLF001


@pytest.mark.spec("backends.md#the-two-backends")
def test_each_reconnect_delay_is_random_up_to_its_bound() -> None:
    assert pubsub._reconnect_delay(0) == 0  # noqa: SLF001
    delays = [pubsub._reconnect_delay(3) for _ in range(200)]  # noqa: SLF001

    assert all(0 <= delay <= pubsub._reconnect_bound(3) for delay in delays)  # noqa: SLF001
    # Up to the bound, not up to the one before it, and spread, not one value.
    assert max(delays) > pubsub._reconnect_bound(2)  # noqa: SLF001
    assert len(set(delays)) > len(delays) // 2


@pytest.mark.spec("backends.md#the-two-backends")
@pytest.mark.parametrize("library", LIBRARIES)
@pytest.mark.asyncio
async def test_the_listener_tries_again_at_once_then_after_growing_delays(
    monkeypatch: pytest.MonkeyPatch, library: str
) -> None:
    # Nothing listens on port 1: every connect fails at once, and the listener goes on.
    asked: list[int] = []

    def delay(attempt: int) -> float:
        asked.append(attempt)
        return 0.01

    monkeypatch.setattr(pubsub, "_reconnect_delay", delay)
    backend = _built(_forced(library), "redis://127.0.0.1:1/0")

    with pytest.raises(backend._library.ConnectionError):  # noqa: SLF001
        await asyncio.wait_for(backend.subscribe(["a"]), 5)
    wanted = [0, 1, 2, 3, 4]
    deadline = time.monotonic() + 5
    while len(asked) < len(wanted) and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    assert asked[: len(wanted)] == wanted
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    assert not listener.task.done()
    listener.task.cancel()
    await asyncio.gather(listener.task, return_exceptions=True)
