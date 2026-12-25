"""`PubSubBackend`: processes joined by Valkey or Redis (docs/spec/backends.md#the-two-backends).

The only module that imports a client library, and only when the backend is built, so that
a project without one can still import it (`manage.py check` reports the missing extra).
Times are in milliseconds.
"""

import asyncio
import collections
import contextlib
import hashlib
import logging
import os
import random
import re
import threading
import time
import weakref
from collections.abc import AsyncIterator
from collections.abc import Awaitable
from collections.abc import Callable
from types import ModuleType
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from django_live_fragments import conf
from django_live_fragments.backends.base import CLOSED
from django_live_fragments.backends.base import REFRESH_ALL
from django_live_fragments.backends.base import Backend
from django_live_fragments.backends.base import Subscription

LIBRARIES = ("valkey", "redis")
# Each scheme the backend accepts, as each library writes it; `unix://` is passed on.
SCHEMES = {
    "valkey": {"valkey": "valkey", "valkeys": "valkeys", "redis": "valkey", "rediss": "valkeys", "unix": "unix"},
    "redis": {"valkey": "redis", "valkeys": "rediss", "redis": "redis", "rediss": "rediss", "unix": "unix"},
}
# The command connections one listener keeps, however many streams it serves.
_COMMAND_CONNECTIONS = 10
# A time the package stores on the bus, in ms (docs/spec/wire-format.md#frames).
_STORED_TIME = re.compile(rb"[0-9]{1,15}")
# What a URL's scheme may be (RFC 3986), so that a refused URL's message names no more of it.
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")

logger = logging.getLogger("django_live_fragments")


def _import(name: str) -> ModuleType:
    # Imported here, not at the top, so the module imports without either library.
    if name == "valkey":
        import valkey  # noqa: PLC0415
        import valkey.asyncio  # noqa: PLC0415
        import valkey.asyncio.retry  # noqa: PLC0415
        import valkey.backoff  # noqa: PLC0415
        import valkey.retry  # noqa: PLC0415

        return valkey
    import redis  # noqa: PLC0415
    import redis.asyncio  # noqa: PLC0415
    import redis.asyncio.retry  # noqa: PLC0415
    import redis.backoff  # noqa: PLC0415
    import redis.retry  # noqa: PLC0415

    return redis


def _import_library(backend: type["PubSubBackend"]) -> ModuleType:
    """The client library `backend` uses, imported; `ImproperlyConfigured` naming the extra if missing."""
    chosen = backend.client_library
    if chosen is not None and chosen not in LIBRARIES:
        msg = f"{backend.__name__}.client_library must be 'valkey', 'redis' or None, not {chosen!r}."
        raise ImproperlyConfigured(msg)
    candidates = LIBRARIES if chosen is None else (chosen,)
    for name in candidates:
        try:
            return _import(name)
        except ImportError:
            continue
    extra = candidates[0]
    msg = f"{backend.__name__} needs the {extra} client library: pip install 'django-htmx-live-fragments[{extra}]'" + (
        ", or [redis] for redis-py." if chosen is None else "."
    )
    raise ImproperlyConfigured(msg)


def _for_library(library: ModuleType, url: str) -> str:
    """`url` with its scheme as `library` writes it."""
    scheme, separator, rest = url.partition("://")
    written = SCHEMES[library.__name__].get(scheme) if separator else None
    if written is None:
        # Never the URL itself: it may carry the bus password.
        found = f"not {scheme}://" if separator and _SCHEME.fullmatch(scheme) else "and it has no scheme"
        msg = (
            f"LIVE_FRAGMENTS['BACKEND_URL'] must start with valkey://, valkeys://, redis://, rediss:// "
            f"or unix://, {found}."
        )
        raise ImproperlyConfigured(msg)
    return f"{written}://{rest}"


def _hashed(topic: str) -> str:
    # Bounded, and safe in a key or a channel name, whatever the topic holds.
    return hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]


def _close(connections: list[Any]) -> None:
    # A library's disconnect() shuts a socket down only in the process that opened it, so a
    # forked child closing its copy leaves the parent's connection open.
    for connection in connections:
        connection.disconnect()


class _Publisher:
    """The connections one process publishes on, each used by one thread at a time."""

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.lock = threading.Lock()
        self.idle: list[Any] = []
        # Closed when the publisher is dropped: by a forked child, or with a backend that
        # `get_backend()` replaced.
        weakref.finalize(self, _close, self.idle)


class PubSubBackend(Backend):
    client_library: str | None = None

    def __init__(self) -> None:
        self._library = _import_library(type(self))
        url = _for_library(self._library, conf.live_settings().BACKEND_URL)
        # Parsed once; each connection's timeouts are set per publish, after parsing, so
        # that an option in the URL's query string can't lengthen them.
        no_retries = self._library.retry.Retry(self._library.backoff.NoBackoff(), 0)
        pool = self._library.ConnectionPool.from_url(url, retry=no_retries)
        self._connection_class = pool.connection_class
        self._connection_kwargs = dict(pool.connection_kwargs)
        self._publisher = _Publisher()
        # Set after parsing, so that no option in the URL's query string brings a timeout
        # or retries back to the subscription; the listener sees every drop and checks
        # liveness itself (docs/spec/backends.md#pubsubbackend-and-its-client-libraries).
        asyncio_pool = self._library.asyncio.ConnectionPool.from_url(url)
        self._asyncio_connection_class = asyncio_pool.connection_class
        async_no_retries = self._library.asyncio.retry.Retry(self._library.backoff.NoBackoff(), 0)
        self._command_kwargs = {**asyncio_pool.connection_kwargs, "retry": async_no_retries}
        self._subscription_kwargs = {**self._command_kwargs, "socket_timeout": None}
        # A PubSub reconnects in its retry's failure handler even with no retries, and the
        # socket it opens when a command meets a dropped connection is left unclosed; a retry
        # that handles no error never calls it.
        no_reconnect = self._library.asyncio.retry.Retry(self._library.backoff.NoBackoff(), 0, supported_errors=())
        self._pubsub_kwargs = {**self._subscription_kwargs, "retry": no_reconnect}
        # Each running listener, by its event loop; a listener removes itself when it stops.
        self._listeners: dict[asyncio.AbstractEventLoop, _Listener] = {}

    def _asyncio_pool(self, kwargs: dict[str, Any]) -> Any:
        return self._library.asyncio.ConnectionPool(connection_class=self._asyncio_connection_class, **kwargs)

    def _command_pool(self) -> Any:
        # A command waits for a free connection instead of opening one per stream, or failing
        # as redis-py's pool does past 100; the caller's deadline bounds the wait.
        return self._library.asyncio.BlockingConnectionPool(
            connection_class=self._asyncio_connection_class,
            max_connections=_COMMAND_CONNECTIONS,
            timeout=None,
            **self._command_kwargs,
        )

    def _new_connection(self) -> Any:
        return self._connection_class(**self._connection_kwargs)

    def _current_publisher(self) -> _Publisher:
        # A forked child gets its own connections; the parent's sockets are never used, nor
        # shut down, in the child.
        publisher = self._publisher
        if publisher.pid != os.getpid():
            publisher = self._publisher = _Publisher()
        return publisher

    def publish(self, topic: str) -> None:
        deadline = time.monotonic() + conf.PUBLISH_TIMEOUT
        ms = str(_now_ms())
        commands: list[tuple[object, ...]] = [
            ("MULTI",),
            ("SET", f"lf:last:{_hashed(topic)}", ms, "EX", int(conf.LAST_PUBLISHED_TTL)),
            ("PUBLISH", f"lf:{_hashed(topic)}", ms),
            ("EXEC",),
        ]
        publisher = self._current_publisher()
        with publisher.lock:
            connection = publisher.idle.pop() if publisher.idle else None
        try:
            connection = self._send(connection, commands, deadline)
        except self._library.ConnectionError:
            # A connection the server or a proxy closed while it idled fails at once.
            connection = self._send(None, commands, deadline)
        with publisher.lock:
            publisher.idle.append(connection)

    def _send(self, connection: Any, commands: list[tuple[object, ...]], deadline: float) -> Any:
        """Sends `commands` in one transaction and reads every reply; returns the connection."""
        try:
            if connection is None:
                connection = self._new_connection()
                connection.socket_connect_timeout = connection.socket_timeout = self._left(deadline)
                connection.connect()
            self._wait_at_most(connection, deadline)
            connection.send_packed_command(connection.pack_commands(commands))
            refused = None
            for _ in commands:
                self._wait_at_most(connection, deadline)
                try:
                    connection.read_response()
                except self._library.ResponseError as error:
                    # A full bus refuses the SET, so EXEC aborts and nothing is published.
                    refused = refused or error
        except BaseException:
            if connection is not None:
                connection.disconnect()
            raise
        if refused is not None:
            connection.disconnect()
            raise refused
        return connection

    def _wait_at_most(self, connection: Any, deadline: float) -> None:
        # Each library sets its socket's timeout when it connects, and valkey-py's reads take
        # no timeout of their own, so this is how a wait ends at the deadline. It bounds each
        # recv: a reply that arrives in pieces can still run past (docs/spec/backends.md).
        connection._sock.settimeout(self._left(deadline))  # noqa: SLF001

    def _left(self, deadline: float) -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            msg = f"No reply within PUBLISH_TIMEOUT ({conf.PUBLISH_TIMEOUT} s)."
            raise self._library.TimeoutError(msg)
        return left

    def _current_listener(self) -> "_Listener":
        # One listener per event loop: an asyncio connection opened on one can't be used
        # from another. A stopped listener has removed itself, so the next caller starts one.
        loop = asyncio.get_running_loop()
        listener = self._listeners.get(loop)
        if listener is None:
            listener = self._listeners[loop] = _Listener(self, loop)
        return listener

    async def subscribe(self, topics: list[str]) -> Subscription:
        listener = self._current_listener()
        subscription = _PubSubSubscription(listener, {f"lf:{_hashed(topic)}": topic for topic in topics})
        # Fanned out to before its SUBSCRIBE is sent, so nothing published after the bus
        # confirmed it is missed.
        listener.add(subscription)
        try:
            await listener.until_live()
            await listener.subscribe()
        except BaseException:
            listener.forget(subscription)
            raise
        return subscription

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        if not topics:
            return {}
        values = await self._read("MGET", *(f"lf:last:{_hashed(topic)}" for topic in topics))
        return {
            topic: _stored_time(f"lf:last:{_hashed(topic)}", value)
            for topic, value in zip(topics, values, strict=True)
            if value is not None
        }

    async def last_gap(self) -> int | None:
        value = await self._read("GET", "lf:gap")
        return None if value is None else _stored_time("lf:gap", value)

    async def _read(self, *command: object) -> Any:
        # The caller's deadline bounds the read: a connect's reads share CONNECT_TIMEOUT. A
        # cancelled command disconnects its connection, so no reply is left behind on it.
        commands = self._current_listener().commands
        # In a task of its own: redis-py keeps an exception it caught while opening a
        # connection (its maintenance-notifications probe) in a reference cycle, whose frames
        # reach up to the caller's, and so to a stream's response, whose close then waits for
        # the cyclic garbage collector (docs/spec/stream.md#the-stream-view).
        return await asyncio.ensure_future(self._read_once_more(commands, command))

    async def _read_once_more(self, commands: Any, command: tuple[object, ...]) -> Any:
        try:
            return await commands.execute_command(*command)
        except self._library.ConnectionError:
            # A connection the server or a proxy closed while it idled fails at once.
            return await commands.execute_command(*command)

    def confirmed_time(self) -> int:
        listener = self._listeners.get(asyncio.get_running_loop())
        if listener is None or listener.confirmed is None:
            msg = "confirmed_time() is read only after a subscribe has returned."
            raise RuntimeError(msg)
        return listener.confirmed


def _now_ms() -> int:
    return int(time.time() * 1000)


def _stored_time(key: str, value: bytes | str) -> int:
    """The time `key` holds; one that isn't a time is read as now, so it costs refreshes, not connects."""
    raw = value.encode("utf-8", "replace") if isinstance(value, str) else value
    if _STORED_TIME.fullmatch(raw):
        return int(raw)
    logger.warning("The bus key %s holds %.40r, which isn't a time; read as now. Delete the key.", key, value)
    return _now_ms()


def _reconnect_bound(attempt: int) -> float:
    """The most the listener waits before reconnect attempt `attempt`, counted from 0 after each connect."""
    if attempt == 0:
        return 0
    first, cap = conf.RECONNECT_BACKOFF
    # The exponent is bounded so that a long outage's count of attempts can't overflow a float.
    return min(first * 2.0 ** min(attempt - 1, 64), cap)


def _reconnect_delay(attempt: int) -> float:
    """The random delay before reconnect attempt `attempt`, so that workers don't reconnect in step."""
    bound = _reconnect_bound(attempt)
    return random.uniform(0, bound) if bound else 0.0  # noqa: S311


async def _close_quietly(pubsub: Any) -> None:
    """Close a `PubSub` and every connection of its pool, which a library's own reconnect may have opened."""
    with contextlib.suppress(Exception):
        await pubsub.aclose()
    with contextlib.suppress(Exception):
        await pubsub.connection_pool.disconnect()


class _PubSubSubscription(Subscription):
    def __init__(self, listener: "_Listener", channels: dict[str, str]) -> None:
        super().__init__()
        self.listener = listener
        # Each channel, and the topic it is the hash of.
        self.channels = channels

    async def close(self) -> None:
        self.listener.forget(self)


class _Listener:
    """One event loop's subscription connection, the task that alone reads it, and the
    command connections of its reads (docs/spec/backends.md#the-two-backends)."""

    def __init__(self, backend: PubSubBackend, loop: asyncio.AbstractEventLoop) -> None:
        self.backend = backend
        self.library = backend._library  # noqa: SLF001
        self.loop = loop
        self.listeners = backend._listeners  # noqa: SLF001
        self.pubsub = self._new_pubsub()
        self.commands = self.library.asyncio.Redis(connection_pool=backend._command_pool())  # noqa: SLF001
        # The connect's own commands (the marker, the gap), on a connection whose timeouts no
        # option in BACKEND_URL sets, like the subscription's: each is a step of the connect.
        self.connecting = self.library.asyncio.Redis(
            connection_pool=backend._asyncio_pool(backend._subscription_kwargs)  # noqa: SLF001
        )
        self.fan_out: dict[str, set[_PubSubSubscription]] = {}
        # Every subscription served, also one of no topics, which no channel fans out to: each
        # gets REFRESH_ALL after a reconnect and CLOSED when the listener stops.
        self.serving: set[_PubSubSubscription] = set()
        # Channels that lost their last subscription, for the task that unsubscribes them.
        self.unused: set[str] = set()
        self.unsubscribing: asyncio.Task[None] | None = None
        # The tasks that release `sending` for a cancelled subscribe once its batch is confirmed,
        # and those that close a lost connection's PubSub.
        self.releasing: set[asyncio.Task[None]] = set()
        # The lost connections' PubSubs whose pool hasn't disconnected yet.
        self.lost: set[Any] = set()
        # Every channel the bus has confirmed on this connection.
        self.subscribed: set[str] = set()
        # Each channel sent and not yet confirmed, and the batches that wait for it: the
        # channels each still waits for, and the event set when none is left.
        self.waiting: dict[str, list[tuple[set[str], asyncio.Event]]] = {}
        # One SUBSCRIBE at a time, each held until the bus confirmed it. A channel counts
        # only once confirmed, so a subscribe behind one that was cancelled sends it again.
        # A channel whose last subscription goes while it is unconfirmed is unsubscribed by
        # `_unsubscribe`, which takes this lock after the confirmation.
        self.sending = asyncio.Lock()
        # When each PING not yet answered was sent.
        self.pings: collections.deque[int] = collections.deque()
        # While connecting, when (loop time) the confirmations' step began or last made progress.
        self.progress = 0.0
        self.confirmed: int | None = None
        # Set while connected. `settled` is set once the attempt under way has ended, either way.
        self.live = asyncio.Event()
        self.settled = asyncio.Event()
        # Why the listener isn't connected, and since when (loop time) during an outage.
        self.down: BaseException | None = None
        self.down_since: float | None = None
        self.stopped = False
        self.task = loop.create_task(self._run())

    def _new_pubsub(self) -> Any:
        # A new one for each connect, on a pool of its own: a PubSub that reconnects
        # resubscribes every channel it knows in one SUBSCRIBE, which the bus may cut.
        pool = self.backend._asyncio_pool(self.backend._pubsub_kwargs)  # noqa: SLF001
        return self.library.asyncio.client.PubSub(connection_pool=pool)

    def add(self, subscription: _PubSubSubscription) -> None:
        self.serving.add(subscription)
        for channel in subscription.channels:
            self.fan_out.setdefault(channel, set()).add(subscription)

    def forget(self, subscription: _PubSubSubscription) -> None:
        self.serving.discard(subscription)
        for channel in subscription.channels:
            subscribed = self.fan_out.get(channel)
            if subscribed is not None:
                subscribed.discard(subscription)
                if not subscribed:
                    del self.fan_out[channel]
                    self.unused.add(channel)
        # The UNSUBSCRIBE is sent by a task, so that close() never waits for the bus.
        if self.unused and (self.unsubscribing is None or self.unsubscribing.done()):
            self.unsubscribing = self.loop.create_task(self._unsubscribe())

    async def _unsubscribe(self) -> None:
        """UNSUBSCRIBE each confirmed channel that still has no subscription."""
        async with self.sending:
            while self.unused and not self.stopped:
                # Out of `subscribed` before the send, so a subscribe after it sends SUBSCRIBE again.
                channels = [
                    channel for channel in self.unused if channel in self.subscribed and channel not in self.fan_out
                ]
                self.unused.clear()
                if not channels:
                    # With no channel, UNSUBSCRIBE would drop every one.
                    continue
                self.subscribed.difference_update(channels)
                try:
                    await self.pubsub.unsubscribe(*channels)
                except Exception:  # noqa: BLE001
                    # The connection is broken, and the listener's own read ends it.
                    return

    async def until_live(self) -> None:
        """Return while connected, once an attempt under way has connected; raise while down or stopped."""
        await self.settled.wait()
        if not self.live.is_set():
            raise self._not_connected()

    async def subscribe(self) -> None:
        """Subscribe every channel served on the live connection; return once the bus confirmed them."""

        async def confirmed(done: asyncio.Event) -> None:
            await done.wait()

        await self._subscribe(confirmed)

    async def _subscribe(
        self, confirmed: Callable[[asyncio.Event], Awaitable[None]], *, connecting: bool = False
    ) -> None:
        await self.sending.acquire()
        unconfirmed: asyncio.Event | None = None
        pubsub = self.pubsub
        try:
            if not connecting and not self.live.is_set():
                # The connection this subscribe waited for was lost meanwhile.
                raise self._not_connected()  # noqa: TRY301
            # Every channel served and unconfirmed goes, the ones of the connects waiting behind
            # this one included, which then find theirs confirmed: they share this round trip.
            # Read now, so a connect that left while waiting is in it no more.
            new = [channel for channel in self.fan_out if channel not in self.subscribed]
            # The bus queues all of one command's confirmations before it sends the first,
            # and closes a connection whose queue passes its output buffer limit.
            for start in range(0, len(new), conf.SUBSCRIBE_BATCH):
                batch = new[start : start + conf.SUBSCRIBE_BATCH]
                left, done = set(batch), asyncio.Event()
                for channel in batch:
                    self.waiting.setdefault(channel, []).append((left, done))
                # A connect's send counts against its confirmations' deadline; a stream's
                # subscribe has the stream's CONNECT_TIMEOUT.
                async with self._confirmations() if connecting else contextlib.nullcontext():
                    await pubsub.subscribe(*batch)
                try:
                    await confirmed(done)
                except asyncio.CancelledError:
                    unconfirmed = done
                    raise
                if left:
                    # Woken unconfirmed: the connection was lost, or the listener stopped.
                    raise self._not_connected()  # noqa: TRY301
        except BaseException:
            if pubsub is not self.pubsub:
                # Sent on a PubSub replaced meanwhile, which its library may have reconnected.
                await _close_quietly(pubsub)
            raise
        finally:
            if unconfirmed is None or unconfirmed.is_set():
                self.sending.release()
            else:
                self._release_once(unconfirmed)

    def _release_once(self, done: asyncio.Event) -> None:
        # A batch sent and cancelled holds `sending` until the bus confirms it, or the listener
        # stops, so no UNSUBSCRIBE overtakes it. A cancel during the send disconnects instead.
        async def release() -> None:
            await done.wait()
            self.sending.release()

        task = self.loop.create_task(release())
        self.releasing.add(task)
        task.add_done_callback(self.releasing.discard)

    def _not_connected(self) -> Exception:
        message = "The bus listener stopped." if self.stopped else "The bus listener is not connected."
        error: Exception = self.library.ConnectionError(message)
        error.__cause__ = self.down
        return error

    def _subscriptions(self) -> set[_PubSubSubscription]:
        return set(self.serving)

    async def _run(self) -> None:
        # Every attempt after the first is a reconnect, also after a first connect that failed.
        reconnect, attempt = False, 0
        try:
            while True:
                self.settled.clear()
                try:
                    await self._connect(reconnect=reconnect)
                    attempt = 0
                    self._now_live(reconnect=reconnect)
                    await self._serve()
                except Exception as error:  # noqa: BLE001
                    # Any failure, a dropped connection included: the streams stay subscribed,
                    # and get REFRESH_ALL once the listener is back.
                    await self._lose(error)
                reconnect = True
                await asyncio.sleep(_reconnect_delay(attempt))
                attempt += 1
        finally:
            # Only a cancelled task gets here: its event loop closing.
            self.stopped = True
            # Removed at once, so that the next subscribe on this loop starts a new listener.
            if self.listeners.get(self.loop) is self:
                del self.listeners[self.loop]
            for subscription in self._subscriptions():
                subscription._put(CLOSED)  # noqa: SLF001
            self.live.clear()
            self.settled.set()
            self._release_waiters()
            await _close_quietly(self.pubsub)
            # A close task cancelled before its first step never reaches its own disconnect.
            for lost in list(self.lost):
                with contextlib.suppress(Exception):
                    await lost.connection_pool.disconnect()
            # A client handed its pool leaves the pool's connections open when it closes.
            await self.commands.connection_pool.disconnect()
            await self.connecting.connection_pool.disconnect()

    def _release_waiters(self) -> None:
        # Each subscribe waiting for a confirmation the connection will never bring then raises.
        for batches in self.waiting.values():
            for _, done in batches:
                done.set()
        self.waiting.clear()
        self.subscribed.clear()

    async def _lose(self, error: Exception) -> None:
        """The connection is gone: wake what waits on it, and close its PubSub, which may have reconnected."""
        if self.down_since is None:
            self.down_since = self.loop.time()
            logger.warning("The bus listener lost its connection, and reconnects: %r", error)
        self.down = error
        self.live.clear()
        self._release_waiters()
        self.pings.clear()
        old, self.pubsub = self.pubsub, self._new_pubsub()
        self.settled.set()
        # Apart from the next attempt: a close may wait for data the lost connection never sends.
        self.lost.add(old)
        task = self.loop.create_task(self._close_lost(old))
        self.releasing.add(task)
        task.add_done_callback(self.releasing.discard)

    async def _close_lost(self, pubsub: Any) -> None:
        # A close past the deadline is abandoned, but the pool still disconnects, so no
        # socket is left open. A failure here is not logged: `_lose` has logged the loss.
        # The disconnect also runs when the task is cancelled, as its event loop closes.
        try:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(conf.PUBLISH_TIMEOUT):
                    await pubsub.aclose()
        finally:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(conf.PUBLISH_TIMEOUT):
                    await pubsub.connection_pool.disconnect()
            self.lost.discard(pubsub)

    def _now_live(self, *, reconnect: bool) -> None:
        if reconnect:
            # Whatever was published while the listener was away reached no stream.
            subscriptions = self._subscriptions()
            for subscription in subscriptions:
                subscription._put(REFRESH_ALL)  # noqa: SLF001
            down = self.loop.time() - (self.down_since or self.loop.time())
            logger.info(
                "The bus listener reconnected after %.1f s down, and sent refresh-all to %d subscriptions.",
                down,
                len(subscriptions),
            )
        self.down = self.down_since = None
        self.live.set()
        self.settled.set()

    async def _connect(self, *, reconnect: bool) -> None:
        """Every channel served, in batches; the marker checked and the gap recorded; then a
        PING whose reply starts the confirmed time (docs/spec/backends.md#the-two-backends).

        Each step fails after PUBLISH_TIMEOUT: with no socket timeout, a step on a path that
        drops traffic would wait forever (docs/spec/backends.md#pubsubbackend-and-its-client-libraries).
        """
        async with self._step("opening the subscription connection"):
            await self.pubsub.connect()

        async def read_until(done: asyncio.Event) -> None:
            while not done.is_set():
                async with self._confirmations():
                    message = await self.pubsub.get_message(timeout=None)
                self._handle(message)

        self.progress = self.loop.time()
        await self._subscribe(read_until, connecting=True)
        # A bus without the marker lost its data, publish times included, perhaps while no
        # listener was connected to notice (docs/spec/stream.md#stream-lifecycle).
        if await self._command("GET", "lf:alive") is None:
            # The gap first, so that a listener that finds the marker finds the gap too.
            await self._record_gap()
            await self._command("SET", "lf:alive", 1)
        elif reconnect:
            await self._record_gap()
        async with self._step("the first PING"):
            await self._ping()
            while self.pings:
                self._handle(await self.pubsub.get_message(timeout=None))

    @contextlib.asynccontextmanager
    async def _step(self, what: str, deadline: float | None = None) -> AsyncIterator[None]:
        """A step of the connect, failing after PUBLISH_TIMEOUT or at `deadline` (loop time)."""
        try:
            async with asyncio.timeout_at(self.loop.time() + conf.PUBLISH_TIMEOUT if deadline is None else deadline):
                yield
        except TimeoutError as error:
            msg = f"No reply to {what} within PUBLISH_TIMEOUT ({conf.PUBLISH_TIMEOUT} s)."
            raise self.library.TimeoutError(msg) from error

    def _confirmations(self) -> contextlib.AbstractAsyncContextManager[None]:
        # Counted from the last confirmation, across every batch: their number grows with the
        # topics, and a bus that keeps confirming is answering.
        return self._step("the SUBSCRIBE commands", self.progress + conf.PUBLISH_TIMEOUT)

    async def _record_gap(self) -> None:
        # Stamped once the bus answers again, never when the connection was lost: a page
        # rendered during the outage must count as older than the gap.
        await self._command("SET", "lf:gap", _now_ms(), "EX", int(conf.LAST_PUBLISHED_TTL))

    async def _command(self, *command: object) -> Any:
        async with self._step(f"{command[0]} {command[1]}"):
            return await self.backend._read_once_more(self.connecting, command)  # noqa: SLF001

    async def _serve(self) -> None:
        # The connection is dead when a PING has no reply by the time the next one is due.
        while True:
            next_ping = self.loop.time() + conf.LIVENESS_INTERVAL
            while (left := next_ping - self.loop.time()) > 0:
                self._handle(await self.pubsub.get_message(timeout=left))
            # A loop busy past the interval leaves a reply that has arrived unread.
            while self.pings and (message := await self.pubsub.get_message(timeout=0)) is not None:
                self._handle(message)
            if self.pings:
                raise self._no_reply()
            try:
                async with asyncio.timeout(conf.LIVENESS_INTERVAL):
                    await self._ping()
            except TimeoutError as error:
                raise self._no_reply() from error

    def _no_reply(self) -> Exception:
        msg = f"No reply to a PING within LIVENESS_INTERVAL ({conf.LIVENESS_INTERVAL} s)."
        error: Exception = self.library.TimeoutError(msg)
        return error

    async def _ping(self) -> None:
        # Stamped before it is sent: every publish the bus handled before the PING reaches
        # this connection before its reply (docs/spec/wire-format.md#time).
        self.pings.append(_now_ms())
        await self.pubsub.ping()

    def _handle(self, message: dict[str, Any] | None) -> None:
        if message is None:
            return
        kind = message["type"]
        raw = message.get("channel")
        channel: str = raw.decode() if isinstance(raw, bytes) else str(raw)
        if kind == "message":
            for subscription in self.fan_out.get(channel, ()):
                subscription._put(subscription.channels[channel])  # noqa: SLF001
        elif kind == "subscribe" and channel in self.waiting:
            # A confirmation nothing waits for comes from the library's own resubscribe: a
            # PubSub whose connection dropped connects again, and resubscribes, on its next send.
            self.progress = self.loop.time()
            self.subscribed.add(channel)
            for left, done in self.waiting.pop(channel):
                left.discard(channel)
                if not left:
                    done.set()
        elif kind == "pong":
            self.confirmed = self.pings.popleft()
