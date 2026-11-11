# Backends

## What a backend does

```
any process (web, worker, cron)           web worker process (uvicorn), 1 of W
  refresh("room:2")                         ┌────────────────────────────────────┐
    └─ SET + PUBLISH ──► Valkey ──────────► │ 1 listener connection (SUBSCRIBE)  │
                                            │   └─► queue for each matching tab  │
                                            │ tab A: stream coroutine ◄─ queue   │
                                            │ tab B: stream coroutine ◄─ queue   │
                                            │ … thousands per worker             │
                                            └────────────────────────────────────┘
```

- **No process or thread per client.** Each open tab is one coroutine and one socket in
  some worker; while idle it holds no thread and no database connection.
- **Publishing** sends one small message to the bus, from any process, without the
  fragment registry.
- **Subscribing:** each web worker has one listener holding one bus connection, subscribed
  to the union of its streams' topics (refcounted: subscribed with the first stream that
  needs a topic, unsubscribed after the last). It puts each arriving topic into every
  matching stream's queue.
- **A stream is pinned to one worker; its refreshes are not.** The load balancer sends
  refreshes to any worker. No sticky sessions are needed, because the bus connects all
  workers.
- **The limits, in the order you meet them:** the browser's ~6 HTTP/1.1 connections per
  origin (use HTTP/2 at the edge), file descriptors per worker (`ulimit -n`), memory per
  stream (tens of KB), and above all the **refresh load**, which sizes a deployment more
  than the number of connections does:

  > refresh load ≈ writes per second to a topic × viewers of that topic × fragments on
  > their page bound to it

  A write that adds or removes a fragment on the page (a live list's membership, in
  [recipes.md](recipes.md#pattern-b-a-live-container-with-live-items)) also costs a
  connect per viewer: the handover runs `allowed()` and `refresh_on()` for every ref on
  the page.

## Interface

```python
class Backend(ABC):
    def publish(self, topic: str) -> None: ...  # sync, safe from any thread
    async def subscribe(self, topics: list[str]) -> Subscription: ...  # returns once live
    async def last_published(self, topics: list[str]) -> dict[str, int]: ...  # ms; missing = unknown
    async def last_gap(self) -> int | None: ...  # ms of the last bus gap; None = none recorded
    def confirmed_time(self) -> int: ...  # ms; every publish before it reached this process


REFRESH_ALL = object()  # catch-up is impossible: refresh everything
CLOSED = object()  # the listener stopped: the subscription is dead


class Subscription:
    queue: asyncio.Queue[str | object]  # topics that fired, or a marker; bounded (1,000)

    async def close(self) -> None: ...
```

`publish` records the topic's time for `LAST_PUBLISHED_TTL` before it sends
([stream.md](stream.md#the-stream-view), catch-up order). A queue that overflows is
emptied and gets `REFRESH_ALL`. The markers are objects, not strings, so no topic can be
mistaken for one. The interface never assumes one bus connection per subscriber, which is
what lets one listener per process serve thousands of streams.

**Why:** [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md), [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md)

## The two backends

| Backend | Use | Shape |
|---|---|---|
| `django_live_fragments.backends.memory.MemoryBackend` (the default) | one process: development, tests | last-published times in a dict; no gaps, since there is no bus to lose. In `DEBUG` it logs a publish that reached no subscriber |
| `django_live_fragments.backends.pubsub.PubSubBackend` | more than one process | one listener task and one bus connection per process, and a sync publisher; the list below |

`PubSubBackend`:

- **subscribes** with refcounted `SUBSCRIBE`/`UNSUBSCRIBE`, and fans out to per-connection
  queues;
- **reconnects** with backoff, then records the last bus gap and sends refresh-all to
  every connection, logging the loss once and the reconnect once
  ([settings.md](settings.md#logging)); on every connect it checks the bus's marker and records a gap if it
  is absent ([stream.md](stream.md#stream-lifecycle));
- **publishes** through a fork-safe sync publisher (one client per pid): `SET … EX` +
  `PUBLISH` in one pipeline ([wire-format.md](wire-format.md#frames));
- **sets no timeout on the subscription**, checks its liveness itself, and puts a deadline
  on every other command ([below](#pubsubbackend-and-its-client-libraries)).

With more than one worker process, `MemoryBackend` silently breaks: a publish in one
worker never reaches streams on another. No check can count worker processes, so a deploy
check warns whenever `MemoryBackend` is configured
([settings.md](settings.md#system-checks)).

**Why:** [one pub/sub backend](../decisions/2026-11-07-one-pubsub-backend.md)

## What the bus and the database must provide

Each of these, when it doesn't hold, breaks catch-up or a refresh silently, so the
deployment docs state them as requirements:

- **A refresh reads committed data.** The publish follows the commit, so a refresh reading
  the primary sees the write; one reading a replica a second behind renders the old state,
  and nothing refreshes it again. Route fragment reads to the primary, or to replicas that
  never lag.
- **One bus per project.** Pub/sub channels ignore the database number in `BACKEND_URL`
  (`/0`, `/1`), while the stored times respect it. Two projects, or staging and
  production, on one Valkey or Redis server would trigger each other's refreshes but catch
  up only from their own times.
- **No eviction of the package's keys.** A `volatile-*` policy evicts keys with an expiry
  first, and every `lf:last:*` key has one; catch-up then misses those publishes. An
  `allkeys-*` policy can also evict the marker, `lf:alive`, which costs a needless
  `refresh-all`. Use
  `maxmemory-policy noeviction`, or enough memory that eviction never starts.
- **No cluster mode.** Catch-up reads many keys in one `MGET`, which a Valkey or Redis
  Cluster refuses when the keys live on different nodes. A single server is supported.

## `PubSubBackend` and its client libraries

- **Extras:** `pip install django-htmx-live-fragments[valkey]` installs `valkey`, and
  `[redis]` installs `redis`. The docs lead with Valkey.
- **Picking the client:** at first use the backend imports `valkey` if it's installed,
  else `redis`, else it raises `ImproperlyConfigured` naming both extras. To force one
  while both are installed, point `BACKEND` at a one-line subclass that sets
  `client_library = "redis"`.
- **URLs:** `valkey://`, `valkeys://`, `redis://` and `rediss://` are all accepted; the
  scheme is rewritten for the client in use.
- **The two clients' APIs are identical** (`valkey-py` is a fork of `redis-py`), so one
  backend serves both.
- `backends/pubsub.py` is the only module that imports either client library.

**The subscription connection sets `socket_timeout=None` explicitly**, whichever library
is in use. It idles by design, and both libraries can default the timeout to 5 s
(`redis-py` 8 always, `valkey-py` 6 when the client is built with `from_url`), which
silently closes an idle subscription behind a stream that keeps sending heartbeats.

**Every other bus command has a deadline**, because something waits for each one:

- A publish blocks the thread that committed (a request, a task) for at most
  `PUBLISH_TIMEOUT` (2 s) in total: connecting, sending and waiting for the reply, the
  client library's retries included. Past that it fails, and `refresh()` logs it
  ([publishing.md](publishing.md)). Without a deadline, a stalled bus would hang every
  request that writes.
- A connect's subscribe and its reads (the last-published times and the last bus gap)
  share the stream view's 5 s limit ([stream.md](stream.md#the-stream-view)).
- The listener's check of the marker and its write of the last bus gap each fail after
  `PUBLISH_TIMEOUT` and count as a failed connect: the listener tries again, sends no
  `refresh-all` until the gap is recorded, and no `subscribe` returns before the marker
  has been checked, so a connect that reads the gap reads it after it was written.

**With no timeout, the listener checks liveness itself.** A connection that stops
answering without closing (a stalled proxy, a half-open TCP connection) would otherwise
block it forever, and the libraries' `health_check_interval` sends a `PING` without a
deadline for the reply. So the listener sends `PING` every 10 s and reconnects when no
reply arrives within 10 s.

**Why:** [one pub/sub backend](../decisions/2026-11-07-one-pubsub-backend.md)
