"""The harness itself: each client library publishes and subscribes on each bus server."""

import uuid
from importlib import import_module

import pytest

from tests.bus.conftest import EXPECTED_IN_CI
from tests.bus_fixtures import IN_CI
from tests.bus_fixtures import SERVERS

SECONDS = 5


@pytest.mark.skipif(not IN_CI, reason="a contributor may run against any server; CI runs against all of them")
def test_ci_names_every_server() -> None:
    assert set(SERVERS) == EXPECTED_IN_CI


@pytest.mark.parametrize("library", ["redis", "valkey"])
def test_a_publish_reaches_a_subscriber(bus_url: str, library: str) -> None:
    # A deadline for every command of this short test. A subscription that idles needs
    # `socket_timeout=None` instead (docs/spec/backends.md).
    client = getattr(import_module(library), library.capitalize()).from_url(bus_url, socket_timeout=SECONDS)
    topic = f"harness:{uuid.uuid4()}"
    try:
        with client.pubsub() as subscription:
            subscription.subscribe(topic)
            # Until the server confirms the subscription, a publish would reach nobody.
            confirmation = subscription.get_message(timeout=SECONDS)
            assert confirmation is not None
            assert confirmation["type"] == "subscribe"

            assert client.publish(topic, "hello") == 1

            message = subscription.get_message(timeout=SECONDS)
            assert message is not None
            assert (message["type"], message["channel"], message["data"]) == ("message", topic.encode(), b"hello")
    finally:
        client.close()
