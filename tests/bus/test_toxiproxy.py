"""The harness itself: a Toxiproxy proxy reaches its bus server, and each fault it injects holds.

The proxy side is read over raw sockets speaking RESP, so what a test sees is what the
proxy did, not how a client library reports it. Each fault is checked in the direction it
acts on: a subscriber idling through the proxy sees what the server pushes, and a command
sent through it is looked for on the server directly.
"""

from __future__ import annotations

import socket
import time
import uuid
from importlib import import_module
from typing import TYPE_CHECKING

import pytest
import redis

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.toxiproxy import Proxy
    from tests.toxiproxy import Toxiproxy

SECONDS = 5
PING = b"*1\r\n$4\r\nPING\r\n"
PONG = b"+PONG\r\n"
LATENCY = 3.0
# The wrong answer, a reply still held after `heal()`, takes `LATENCY`.
PROMPT = 1.5
# Longer than the 5 s a `timeout` toxic waits before closing when `timeout` is 5000.
STALL = 6.0


def command(*args: str) -> bytes:
    return b"".join([f"*{len(args)}\r\n".encode(), *(f"${len(arg.encode())}\r\n{arg}\r\n".encode() for arg in args)])


def connect(proxy: Proxy) -> socket.socket:
    return socket.create_connection((proxy.host, proxy.port), timeout=SECONDS)


def ping(connection: socket.socket, timeout: float = SECONDS) -> bytes:
    connection.settimeout(timeout)
    connection.sendall(PING)
    return connection.recv(len(PONG))


def receive(connection: socket.socket, until: bytes, timeout: float = SECONDS) -> bytes:
    """What arrives on the connection up to and including `until`."""
    connection.settimeout(timeout)
    received = b""
    while until not in received:
        chunk = connection.recv(4096)
        assert chunk, f"the connection closed after {received!r}"
        received += chunk
    return received


def answering(proxy: Proxy) -> socket.socket:
    """A new connection through the proxy, once it has answered a `PING`."""
    connection = connect(proxy)
    try:
        assert ping(connection) == PONG
    except BaseException:
        connection.close()
        raise
    return connection


def subscribed(proxy: Proxy, channel: str) -> socket.socket:
    """A new connection through the proxy, once the server has confirmed its `SUBSCRIBE`."""
    connection = connect(proxy)
    try:
        connection.sendall(command("SUBSCRIBE", channel))
        receive(connection, b":1\r\n")
    except BaseException:
        connection.close()
        raise
    return connection


def ends(connection: socket.socket, data: bytes = PING) -> bool:
    """Whether sending `data` on the connection ends it, rather than going unanswered."""
    connection.settimeout(SECONDS)
    try:
        connection.sendall(data)
        return connection.recv(64) == b""
    except (ConnectionResetError, BrokenPipeError):
        return True


def answers_a_new_connection(proxy: Proxy) -> bool:
    try:
        with connect(proxy) as connection:
            return ping(connection, timeout=1) == PONG
    except OSError:
        return False


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself, around the proxy."""
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.mark.parametrize("library", ["redis", "valkey"])
def test_a_round_trip_through_the_proxy(bus_url: str, bus_proxy: Proxy, library: str) -> None:
    module = import_module(library)
    client_class = getattr(module, library.capitalize())
    through = client_class.from_url(bus_proxy.url_for(bus_url), socket_timeout=SECONDS)
    direct = client_class.from_url(bus_url, socket_timeout=SECONDS)
    key = f"harness:{uuid.uuid4()}"
    try:
        assert through.set(key, "hello", ex=60)
        # Read back from the server itself: the proxy reaches the one `bus_url` names.
        assert direct.get(key) == b"hello"

        # And the client goes through the proxy, not around it.
        bus_proxy.down()
        with pytest.raises(module.ConnectionError):
            through.ping()
        assert direct.ping()
    finally:
        through.close()
        direct.close()


@pytest.mark.timeout(60)
def test_a_stalled_proxy_accepts_and_passes_nothing_either_way(direct: redis.Redis, bus_proxy: Proxy) -> None:
    channel = key = f"harness:{uuid.uuid4()}"
    with subscribed(bus_proxy, channel) as subscriber, answering(bus_proxy) as before:
        bus_proxy.stall()
        # Nothing from the server reaches the subscriber...
        assert direct.publish(channel, "pushed") == 1
        # ...nothing sent through the proxy reaches the server...
        before.sendall(command("SET", key, "1", "EX", "60"))
        with connect(bus_proxy) as during, pytest.raises(TimeoutError):
            # ...and a connection made during the stall is accepted, and answered by no one.
            ping(during, timeout=1)
        # The open connections stay open as long as the stall lasts.
        subscriber.settimeout(STALL)
        with pytest.raises(TimeoutError):
            subscriber.recv(4096)
        with pytest.raises(TimeoutError):
            ping(before, timeout=1)
        assert direct.get(key) is None

    bus_proxy.heal()
    answering(bus_proxy).close()


def test_a_reset_proxy_ends_each_connection_once_data_arrives(direct: redis.Redis, bus_proxy: Proxy) -> None:
    key = f"harness:{uuid.uuid4()}"
    with answering(bus_proxy) as connection:
        bus_proxy.reset()
        # An idle connection stays open...
        connection.settimeout(0.5)
        with pytest.raises(TimeoutError):
            connection.recv(64)
        # ...until a command arrives on it, which ends it before the server sees it.
        assert ends(connection, command("SET", key, "1", "EX", "60"))
    assert direct.get(key) is None

    bus_proxy.heal()
    answering(bus_proxy).close()


@pytest.mark.timeout(60)
def test_latency_holds_what_the_server_sends(direct: redis.Redis, bus_proxy: Proxy) -> None:
    channel = f"harness:{uuid.uuid4()}"
    with subscribed(bus_proxy, channel) as subscriber:
        bus_proxy.latency(int(LATENCY * 1000))
        started = time.monotonic()
        assert direct.publish(channel, "pushed") == 1
        receive(subscriber, b"pushed\r\n", timeout=2 * LATENCY)
        assert time.monotonic() - started >= 0.9 * LATENCY

    bus_proxy.heal()
    with answering(bus_proxy) as connection:
        started = time.monotonic()
        assert ping(connection) == PONG
        assert time.monotonic() - started < PROMPT


def test_a_proxy_down_ends_its_connections_and_answers_no_new_one(bus_proxy: Proxy) -> None:
    with answering(bus_proxy) as connection:
        bus_proxy.down()
        assert ends(connection)
    assert not answers_a_new_connection(bus_proxy)

    bus_proxy.heal()
    assert answers_a_new_connection(bus_proxy)


def test_two_proxies_at_once(toxiproxy: Toxiproxy, bus_name: str, bus_proxy: Proxy) -> None:
    second = toxiproxy.create(upstream=f"{bus_name}:6379")
    try:
        assert second.port != bus_proxy.port
        answering(second).close()
        # A fault and its heal act on their own proxy only.
        second.stall()
        answering(bus_proxy).close()
        bus_proxy.heal()
        with connect(second) as during, pytest.raises(TimeoutError):
            ping(during, timeout=1)
    finally:
        toxiproxy.delete(second)
