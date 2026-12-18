"""The ACL user the deployment docs give, on each real server, with each client library.

`docs/deployment.md`, "A private bus with a password", gives a `user` line limited to the
package's keys and channels. These tests create that user from the docs' own line and run
every command the package sends through it: the listener's connect, catch-up's reads, and
a publish.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

import pytest
import redis
from django.test import override_settings
from django.utils.module_loading import import_string

from tests.pubsub_backends import FORCED
from tests.test_deployment import acl_rules

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django_live_fragments.backends.pubsub import PubSubBackend

SECONDS = 5
# A database no other bus test uses: the marker is missing there, so the connect also
# records the gap and sets the marker, as on a bus that lost its data.
DATABASE = 15


@pytest.fixture(params=["redis", "valkey"])
def library(request: pytest.FixtureRequest) -> str:
    name: str = request.param
    return name


@pytest.fixture
def admin(bus_url: str) -> Iterator[redis.Redis]:
    """The server's default user, on the test's database, for what the test sets up."""
    client = redis.Redis.from_url(urlunsplit(urlsplit(bus_url)._replace(path=f"/{DATABASE}")), socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def acl_url(admin: redis.Redis, bus_url: str) -> Iterator[str]:
    """`BACKEND_URL` for a new user made from the docs' line, under its own name and password."""
    name, password = f"lf-{uuid.uuid4().hex}", uuid.uuid4().hex
    admin.execute_command("ACL", "SETUSER", name, "on", f">{password}", *acl_rules().split())  # type: ignore[no-untyped-call]
    parts = urlsplit(bus_url)
    try:
        yield urlunsplit(parts._replace(netloc=f"{name}:{password}@{parts.hostname}:{parts.port}", path=f"/{DATABASE}"))
    finally:
        admin.execute_command("ACL", "DELUSER", name)  # type: ignore[no-untyped-call]


@pytest.fixture
def build(library: str) -> Callable[[str], PubSubBackend]:
    def built(url: str) -> PubSubBackend:
        with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": url}):
            backend: PubSubBackend = import_string(FORCED[library])()
        return backend

    return built


@pytest.mark.asyncio
async def test_the_documented_acl_user_serves_every_command_the_package_sends(
    admin: redis.Redis, acl_url: str, build: Callable[[str], PubSubBackend], caplog: pytest.LogCaptureFixture
) -> None:
    admin.delete("lf:alive", "lf:gap")
    backend = build(acl_url)
    topic = f"acl:{uuid.uuid4().hex}"
    caplog.set_level(logging.DEBUG, logger="django_live_fragments")

    subscription = await backend.subscribe([topic])
    try:
        assert admin.get("lf:alive") is not None
        assert await backend.last_gap() is not None
        assert await backend.last_published([topic]) == {}
        backend.publish(topic)
        assert await asyncio.wait_for(subscription.queue.get(), SECONDS) == topic
        assert set(await backend.last_published([topic])) == {topic}
    finally:
        await subscription.close()
    # The listener unsubscribes in its own task: the channel's count drops once it has.
    (channel,) = subscription.channels  # type: ignore[attr-defined]
    async with asyncio.timeout(SECONDS):
        while admin.pubsub_numsub(channel)[0][1]:  # noqa: ASYNC110 (the count is on the server)
            await asyncio.sleep(0.01)

    logged = [
        r.getMessage() for r in caplog.records if r.name == "django_live_fragments" and r.levelno >= logging.WARNING
    ]
    assert logged == []


# What the user must not run: the dangerous commands, those that list other keys' and
# channels' names or run code, and any key or channel outside `lf:`.
REFUSED = [
    ("FLUSHALL",),
    ("FLUSHDB",),
    ("CONFIG", "GET", "*"),
    ("SHUTDOWN",),
    ("DEBUG", "SLEEP", "0"),
    ("KEYS", "*"),
    ("SCAN", "0"),
    ("RANDOMKEY",),
    ("PUBSUB", "CHANNELS"),
    ("PUBSUB", "NUMSUB", "other"),
    # Over RESP3, broadcast tracking pushes every key's name as it changes.
    ("CLIENT", "TRACKING", "ON", "BCAST"),
    ("EVAL", "return 1", "0"),
    ("EVAL_RO", "return 1", "0"),
    ("EVALSHA", "e0e1f9fabfc9d4800c877a703b823ac0578ff8db", "0"),
    ("FCALL", "f", "0"),
    ("FCALL_RO", "f", "0"),
    ("SCRIPT", "FLUSH"),
    ("FUNCTION", "FLUSH"),
    ("SET", "sessions:1", "x"),
    ("GET", "lfx"),
    ("PUBLISH", "other", "1"),
    ("PUBLISH", "lfx", "1"),
]


@pytest.mark.parametrize("command", REFUSED, ids=[" ".join(command) for command in REFUSED])
def test_the_documented_acl_user_reaches_nothing_else(
    admin: redis.Redis, acl_url: str, command: tuple[str, ...]
) -> None:
    # A dry run: a rule that let it through would otherwise flush the shared server.
    user = urlsplit(acl_url).username
    reply = admin.execute_command("ACL", "DRYRUN", user, *command)  # type: ignore[no-untyped-call]

    assert reply not in {b"OK", "OK"}
