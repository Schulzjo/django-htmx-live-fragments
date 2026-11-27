"""`PubSubBackend`: processes joined by Valkey or Redis (docs/spec/backends.md#the-two-backends).

The only module that imports a client library, and only when the backend is built, so that
a project without one can still import it (`manage.py check` reports the missing extra).
Times are in milliseconds.
"""

import hashlib
import os
import threading
import time
import weakref
from types import ModuleType
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from django_live_fragments import conf
from django_live_fragments.backends.base import Backend
from django_live_fragments.backends.base import Subscription

LIBRARIES = ("valkey", "redis")
# Each scheme the backend accepts, as each library writes it; `unix://` is passed on.
SCHEMES = {
    "valkey": {"valkey": "valkey", "valkeys": "valkeys", "redis": "valkey", "rediss": "valkeys", "unix": "unix"},
    "redis": {"valkey": "redis", "valkeys": "rediss", "redis": "redis", "rediss": "rediss", "unix": "unix"},
}


def _import(name: str) -> ModuleType:
    # Imported here, not at the top, so the module imports without either library.
    if name == "valkey":
        import valkey  # noqa: PLC0415
        import valkey.backoff  # noqa: PLC0415
        import valkey.retry  # noqa: PLC0415

        return valkey
    import redis  # noqa: PLC0415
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
        msg = (
            f"LIVE_FRAGMENTS['BACKEND_URL'] must start with valkey://, valkeys://, redis://, rediss:// "
            f"or unix://, not {url!r}."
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
        ms = str(int(time.time() * 1000))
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

    async def subscribe(self, topics: list[str]) -> Subscription:
        raise NotImplementedError

    async def last_published(self, topics: list[str]) -> dict[str, int]:
        raise NotImplementedError

    async def last_gap(self) -> int | None:
        raise NotImplementedError

    def confirmed_time(self) -> int:
        raise NotImplementedError
