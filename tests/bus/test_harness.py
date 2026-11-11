"""The harness itself: each client library publishes and subscribes on each bus server."""

import uuid
from importlib import import_module

import pytest

SECONDS = 5


@pytest.mark.parametrize(("library", "client_class"), [("redis", "Redis"), ("valkey", "Valkey")])
def test_a_publish_reaches_a_subscriber(bus_url: str, library: str, client_class: str) -> None:
    client = getattr(import_module(library), client_class).from_url(bus_url, socket_timeout=SECONDS)
    topic = f"harness:{uuid.uuid4()}"
    try:
        with client.pubsub(ignore_subscribe_messages=True) as subscription:
            subscription.subscribe(topic)
            # The server confirms the subscription before a publish can reach it.
            assert subscription.get_message(timeout=SECONDS) is None
            assert subscription.subscribed

            assert client.publish(topic, "hello") == 1

            message = subscription.get_message(timeout=SECONDS)
            assert message is not None
            assert (message["type"], message["channel"], message["data"]) == ("message", topic.encode(), b"hello")
    finally:
        client.close()
