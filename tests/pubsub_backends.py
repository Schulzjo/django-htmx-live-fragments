"""`PubSubBackend` with each client library forced, as a project does while both are installed."""

from django_live_fragments.backends.pubsub import PubSubBackend


class ValkeyPubSubBackend(PubSubBackend):
    client_library = "valkey"


class RedisPubSubBackend(PubSubBackend):
    client_library = "redis"


# The dotted path to point `LIVE_FRAGMENTS["BACKEND"]` at, per library.
FORCED = {
    "valkey": "tests.pubsub_backends.ValkeyPubSubBackend",
    "redis": "tests.pubsub_backends.RedisPubSubBackend",
}
