"""What an open stream holds: no database connection, no transaction, no subscription left behind.

See docs/spec/stream.md#the-stream-view. The tests that watch a connection close make
Django close in-memory databases too; it ignores `close()` on them, and the test project's
databases are in memory.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import sys
import threading
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest
from asgiref.sync import async_to_sync
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connections
from django.db import transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.sqlite3.base import DatabaseWrapper as SQLiteDatabaseWrapper
from django.http import HttpResponse
from django.test import AsyncClient
from django.test import Client
from django.test import TestCase
from django.test import override_settings
from django.utils.deprecation import MiddlewareMixin

from django_live_fragments import LiveFragment
from django_live_fragments import stream
from django_live_fragments.backends import get_backend
from tests.backends import TrackingBackend
from tests.sse import TIMEOUT
from tests.sse import AsgiConnection
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django.http import HttpRequest


VIEW = "stream.md#the-stream-view"

URL = "/_live/stream/"
TOPIC = "topic-c-5d21"
THIS = "tests.test_stream_connections"

# What `conn.user` saw each time its `allowed()` ran: any alias in an atomic block, and whether
# the user was logged in.
user_seen: list[tuple[bool, bool]] = []


@pytest.fixture(autouse=True)
def fragments(registry: None) -> Iterator[None]:
    def plain(self: LiveFragment) -> bool:
        return True

    def reads_the_user(self: LiveFragment) -> bool:
        atomic = any(connections[alias].in_atomic_block for alias in connections)
        user_seen.append((atomic, bool(self.request.user.is_authenticated)))
        return True

    def queries(self: LiveFragment) -> bool:
        User.objects.exists()
        connections["other"].ensure_connection()
        return True

    for name, allowed in [("conn.plain", plain), ("conn.user", reads_the_user), ("conn.query", queries)]:
        attributes = {"name": name, "template": "unused.html", "allowed": allowed, "refresh_on": lambda _: [TOPIC]}
        type(name.replace(".", "_"), (LiveFragment,), attributes)
    user_seen.clear()
    yield
    user_seen.clear()


@pytest.fixture(autouse=True)
def backend() -> Iterator[TrackingBackend]:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.TrackingBackend"}):
        built = get_backend()
        assert isinstance(built, TrackingBackend)
        yield built


class Opened:
    """The connections opened while `recording`, once per open; Django closes them even in memory."""

    def __init__(self) -> None:
        self.recording = False
        self.seen: list[BaseDatabaseWrapper] = []

    def still_open(self) -> list[str]:
        return [wrapper.alias for wrapper in self.seen if wrapper.connection is not None]


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Opened:
    tracker = Opened()
    connect = BaseDatabaseWrapper.connect
    in_memory = SQLiteDatabaseWrapper.is_in_memory_db

    def recording_connect(self: BaseDatabaseWrapper) -> None:
        connect(self)
        if tracker.recording:
            tracker.seen.append(self)

    def is_in_memory_db(self: SQLiteDatabaseWrapper) -> bool:
        # Only the request's connections close; the test's keep the in-memory database alive.
        return self not in tracker.seen and in_memory(self)

    monkeypatch.setattr(BaseDatabaseWrapper, "connect", recording_connect)
    monkeypatch.setattr(SQLiteDatabaseWrapper, "is_in_memory_db", is_in_memory_db)
    return tracker


async def until(condition: Callable[[], bool], within: float = TIMEOUT) -> None:
    async with asyncio.timeout(within):
        # The conditions change in other threads and tasks, which set no event.
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


# ---- transactions ----


@pytest.mark.spec(VIEW)
@pytest.mark.required("atomic requests")
@pytest.mark.parametrize("aliases", [["default", "other"], ["other"]], ids=["every database", "other only"])
@pytest.mark.asyncio
async def test_atomic_requests(aliases: list[str], backend: TrackingBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    assert sorted(connections) == ["default", "other"]
    for alias in aliases:
        monkeypatch.setitem(connections.settings[alias], "ATOMIC_REQUESTS", value=True)

    response = await AsyncClient().get(f"{URL}?f=conn.user&since={now_ms()}")
    assert response.status_code == HTTPStatus.OK
    reader = StreamReader(response)
    backend.publish(TOPIC)
    try:
        await reader.frame()
        refresh = await reader.frame()
    finally:
        await reader.close()

    assert refresh.event == "refresh"
    assert json.loads(refresh.data or "") == ["conn.user"]
    assert user_seen == [(False, False)]


# ---- connections ----


class ProbeMiddleware(MiddlewareMixin):
    """Innermost: its response phase is the first code to run after the view returns."""

    seen: list[list[str]] = []
    opened: Opened | None = None

    def process_response(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        assert self.opened is not None
        ProbeMiddleware.seen.append(self.opened.still_open())
        return response


@pytest.mark.spec(VIEW)
@pytest.mark.django_db(databases=["default", "other"], transaction=True)
@pytest.mark.asyncio
async def test_the_sync_call_closes_its_connections(opened: Opened, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ProbeMiddleware, "seen", [])
    monkeypatch.setattr(ProbeMiddleware, "opened", opened)
    opened.recording = True
    connection = AsgiConnection(f"{URL}?f=conn.query&since={now_ms()}")
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, f"{THIS}.ProbeMiddleware"]):
        connection.start()
    try:
        await connection.message("http.response.body", 0)
    finally:
        await connection.disconnect()

    assert sorted(wrapper.alias for wrapper in opened.seen) == ["default", "other"]
    assert ProbeMiddleware.seen == [[]]


class OtherOpeningMiddleware(MiddlewareMixin):
    """A response phase that opens a connection to the second database."""

    def process_response(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        connections["other"].ensure_connection()
        return response


@pytest.mark.spec(VIEW)
@pytest.mark.django_db(databases=["default", "other"], transaction=True)
@pytest.mark.asyncio
async def test_the_body_closes_the_connections_of_every_database(opened: Opened) -> None:
    opened.recording = True
    connection = AsgiConnection(f"{URL}?f=conn.plain&since={now_ms()}")
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, f"{THIS}.OtherOpeningMiddleware"]):
        connection.start()
        try:
            await connection.message("http.response.body", 0)
            still_open = opened.still_open()
        finally:
            await connection.disconnect()

    assert [wrapper.alias for wrapper in opened.seen] == ["other"]
    assert still_open == []


@pytest.mark.spec(VIEW)
@pytest.mark.required("no held connection")
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_no_held_connection(opened: Opened) -> None:
    def log_in() -> str:
        client = Client()
        client.force_login(User.objects.create_user("alice", password="unused-password"))  # noqa: S106
        return client.cookies[settings.SESSION_COOKIE_NAME].value

    session = await sync_to_async(log_in)()
    cookie = f"{settings.SESSION_COOKIE_NAME}={session}".encode()
    opened.recording = True
    connection = AsgiConnection(f"{URL}?f=conn.user&since={now_ms()}", headers=[(b"cookie", cookie)])
    with override_settings(SESSION_SAVE_EVERY_REQUEST=True):
        connection.start()
        try:
            await connection.message("http.response.body", 0)
            # The first frame is sent: the body's first step is behind it.
            still_open = opened.still_open()
        finally:
            await connection.disconnect()

    assert settings.SESSION_ENGINE == "django.contrib.sessions.backends.db"
    start = await connection.message("http.response.start")
    assert start["status"] == HTTPStatus.OK
    assert user_seen == [(False, True)]
    # The sync call opened one, to read the session and the user; the session save, another.
    assert [wrapper.alias for wrapper in opened.seen] == ["default", "default"]
    assert still_open == []


# ---- the caller's transaction ----


class CloseSpy:
    """Each close of a connection that was inside a transaction; SQLite in memory ignores the close."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.in_atomic: list[str] = []
        # SQLite's wrapper overrides close(); PostgreSQL's doesn't.
        for wrapper_type in {type(connections[alias]) for alias in connections}:
            monkeypatch.setattr(wrapper_type, "close", self._spying(wrapper_type.close))

    def _spying(self, close: Callable[[BaseDatabaseWrapper], None]) -> Callable[[BaseDatabaseWrapper], None]:
        def spying_close(wrapper: BaseDatabaseWrapper) -> None:
            if wrapper.in_atomic_block:
                self.in_atomic.append(wrapper.alias)
            close(wrapper)

        return spying_close


async def connect_and_read_first_frame(url: str, middleware: list[str] | None = None) -> None:
    # Django's test clients, as a user's test has them: unlike the bare ASGI handler, they
    # don't close old connections at the end of a request.
    with override_settings(MIDDLEWARE=middleware or settings.MIDDLEWARE):
        response = await AsyncClient().get(url)
        assert response.status_code == HTTPStatus.OK
        reader = StreamReader(response)
        try:
            await reader.frame()
        finally:
            await reader.close()


class TestStreamInATestCase(TestCase):
    databases = {"default", "other"}

    @pytest.fixture(autouse=True)
    def _spy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.spy = CloseSpy(monkeypatch)

    @pytest.mark.spec(VIEW)
    @pytest.mark.required("stream in a test case")
    async def test_the_tests_next_query_succeeds(self) -> None:
        await sync_to_async(User.objects.create_user)("bob")
        # The sync call opens both databases; the session middleware is in the response phase.
        await connect_and_read_first_frame(f"{URL}?f=conn.query&since={now_ms()}")

        assert self.spy.in_atomic == []
        assert await sync_to_async(User.objects.filter(username="bob").exists)()


@pytest.mark.spec(VIEW)
@pytest.mark.django_db(databases=["default", "other"])
def test_a_connect_under_django_db_closes_no_connection_in_a_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = CloseSpy(monkeypatch)
    User.objects.create_user("carol")
    # A sync test that drives the stream through async_to_sync: the view's sync call and the
    # body run in this thread, on the connection that holds the test's transaction.
    async_to_sync(connect_and_read_first_frame)(
        f"{URL}?f=conn.query&since={now_ms()}", [*settings.MIDDLEWARE, f"{THIS}.OtherOpeningMiddleware"]
    )

    assert spy.in_atomic == []
    assert User.objects.filter(username="carol").exists()


# What the view's sync call left open of the connection a middleware holds in a transaction.
atomic_seen: list[bool] = []


def atomic_middleware(get_response: Callable[[HttpRequest], HttpResponse]) -> Any:
    """Sync: Django runs the view in this thread, inside the transaction it opens."""

    def middleware(request: HttpRequest) -> HttpResponse:
        with transaction.atomic():
            User.objects.exists()
            response = get_response(request)
            atomic_seen.append(not connections["default"].closed_in_transaction)
        return response

    return middleware


@pytest.mark.spec(VIEW)
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_middlewares_transaction_is_closed_by_the_body(opened: Opened, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "atomic_seen", [])
    opened.recording = True
    connection = AsgiConnection(f"{URL}?f=conn.plain&since={now_ms()}")
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, f"{THIS}.atomic_middleware"]):
        connection.start()
        try:
            await connection.message("http.response.body", 0)
            still_open = opened.still_open()
        finally:
            await connection.disconnect()

    assert [wrapper.alias for wrapper in opened.seen] == ["default"]
    # The sync call left it open, inside the middleware's transaction; the body closed it.
    assert atomic_seen == [True]
    assert still_open == []


# ---- login_not_required ----


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_login_required_middleware_doesnt_redirect_the_stream() -> None:
    middleware = [*settings.MIDDLEWARE, "django.contrib.auth.middleware.LoginRequiredMiddleware"]
    with override_settings(MIDDLEWARE=middleware):
        response = await AsyncClient().get(f"{URL}?f=conn.plain&since={now_ms()}")
    assert response.status_code == HTTPStatus.OK, response.status_code
    reader = StreamReader(response)
    try:
        first = await reader.frame()
    finally:
        await reader.close()

    assert first.event == "heartbeat"


# ---- a body that never starts ----


class ResponsePhaseError(Exception):
    """What a middleware raises in its response phase."""


entered = threading.Event()
release = threading.Event()


def _hold() -> None:
    # Hold the response phase open until the test has left; bounded, so no thread outlives a failure.
    entered.set()
    release.wait(TIMEOUT * 2)


def holding_function_middleware(get_response: Callable[[HttpRequest], HttpResponse]) -> Any:
    """Sync only: Django runs it in a thread and the view behind it through `async_to_sync`."""

    def middleware(request: HttpRequest) -> HttpResponse:
        response = get_response(request)
        _hold()
        return response

    return middleware


class HoldingMixinMiddleware(MiddlewareMixin):
    def process_response(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        _hold()
        return response


def replacing_function_middleware(get_response: Callable[[HttpRequest], HttpResponse]) -> Any:
    """Sync only: the stream's response is dropped in the middleware's thread."""

    def middleware(request: HttpRequest) -> HttpResponse:
        get_response(request)
        return HttpResponse("replaced")

    return middleware


class RaisingMiddleware(MiddlewareMixin):
    def process_response(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        msg = "the response phase failed"
        raise ResponsePhaseError(msg)


@pytest.fixture
def gate() -> Iterator[None]:
    entered.clear()
    release.clear()
    yield
    release.set()


@pytest.mark.spec(VIEW)
@pytest.mark.parametrize(
    "middleware",
    [
        pytest.param("holding_function_middleware", id="client leaves during a sync-only middleware"),
        pytest.param("HoldingMixinMiddleware", id="client leaves during a MiddlewareMixin middleware"),
    ],
)
@pytest.mark.usefixtures("gate")
@pytest.mark.asyncio
async def test_the_subscription_is_closed_when_the_client_leaves_before_the_body(
    middleware: str, backend: TrackingBackend
) -> None:
    connection = AsgiConnection(f"{URL}?f=conn.plain&since={now_ms()}")
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, f"{THIS}.{middleware}"]):
        connection.start()
        await until(entered.is_set)
        (subscription,) = backend.subscriptions
        open_before = not backend.closed(subscription)
        leaving = asyncio.ensure_future(connection.disconnect())
        # Django sees the disconnect while the response phase still runs, then drops the response.
        await asyncio.sleep(0.1)
        release.set()
        await leaving

    assert open_before
    assert connection.messages == []
    await until(lambda: backend.closed(subscription))


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_the_subscription_is_closed_when_middleware_replaces_the_response(backend: TrackingBackend) -> None:
    # In debug mode asyncio refuses a call from another thread that isn't thread-safe;
    # otherwise the call is queued and the loop runs it whenever something else wakes it.
    asyncio.get_running_loop().set_debug(True)
    connection = AsgiConnection(f"{URL}?f=conn.plain&since={now_ms()}")
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, f"{THIS}.replacing_function_middleware"]):
        connection.start()
        body = await connection.message("http.response.body", 0)
        await connection.disconnect()

    assert body["body"] == b"replaced"
    (subscription,) = backend.subscriptions
    await until(lambda: backend.closed(subscription))


@pytest.mark.spec(VIEW)
@pytest.mark.usefixtures("gate")
@pytest.mark.asyncio
async def test_the_subscription_is_closed_when_the_client_leaves_during_the_bodys_first_step(
    backend: TrackingBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_connections = stream._close_connections  # noqa: SLF001
    calls: list[None] = []

    def held_close() -> None:
        calls.append(None)
        # The first call is the view's sync call; the second, the body's first step.
        if len(calls) == 2:  # noqa: PLR2004
            _hold()
        close_connections()

    monkeypatch.setattr(stream, "_close_connections", held_close)
    connection = AsgiConnection(f"{URL}?f=conn.plain&since={now_ms()}")
    connection.start()
    await until(entered.is_set)
    (subscription,) = backend.subscriptions
    leaving = asyncio.ensure_future(connection.disconnect())
    await asyncio.sleep(0.1)
    release.set()
    await leaving

    assert [message for message in connection.messages if message["type"] == "http.response.body"] == []
    await until(lambda: backend.closed(subscription))


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_the_subscription_is_closed_when_middleware_raises_before_the_body(
    backend: TrackingBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pytest keeps every record it captures, and with the 500's its traceback, whose frames hold
    # the dropped response; a production handler lets the record go once it has written it.
    monkeypatch.setattr(logging.getLogger("django.request"), "propagate", False)
    # In debug mode asyncio refuses a call from another thread that isn't thread-safe;
    # otherwise the call is queued and the loop runs it whenever something else wakes it.
    asyncio.get_running_loop().set_debug(True)
    connection = AsgiConnection(f"{URL}?f=conn.plain&since={now_ms()}")
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, f"{THIS}.RaisingMiddleware"]):
        connection.start()
        start = await connection.message("http.response.start")
        await connection.disconnect()

    assert start["status"] == HTTPStatus.INTERNAL_SERVER_ERROR
    (subscription,) = backend.subscriptions
    # asgiref keeps the exception it re-raises in a frame of its traceback: a reference cycle,
    # which frees the response at the next collection, in whichever thread allocates.
    await asyncio.to_thread(gc.collect)
    await until(lambda: backend.closed(subscription))
