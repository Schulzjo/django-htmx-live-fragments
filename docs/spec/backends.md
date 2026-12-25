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

- **No process per client, and no working thread.** Each open tab is one coroutine and
  one socket in some worker, and one idle thread: Django's ASGI handler gives every
  request a thread for its sync code (middleware, `allowed()`, `refresh_on()`) and
  keeps it until the response ends, which for a stream is when the stream ends. The
  thread sleeps after the connect; an open stream uses no CPU and holds no database
  connection.
- **Publishing** sends one small message to the bus, from any process, without the
  fragment registry.
- **Subscribing:** each web worker has one listener holding one subscription connection, subscribed
  to the union of its streams' topics (refcounted: subscribed with the first stream that
  needs a topic, unsubscribed after the last). It puts each arriving topic into every
  matching stream's queue.
- **A stream is pinned to one worker; its refreshes are not.** The load balancer sends
  refreshes to any worker. No sticky sessions are needed, because the bus connects all
  workers.
- **The limits, in the order you meet them:** the browser's ~6 HTTP/1.1 connections per
  origin, shared across tabs, which is why HTTP/2 between the browser and the edge is
  required: over HTTP/1.1 each tab's stream holds one, so from the 6th tab of an origin
  no refresh or page load of it gets a connection, in any tab, in Chromium and Safari,
  and a handover needs one more for a moment. Where HTTP/1.1 can't be avoided (uvicorn
  alone, in development), keep to four tabs. Then file descriptors per worker (`ulimit -n`), threads
  per worker (one per open stream: `ulimit -u`, a container's `pids` limit), memory per
  stream (about 80 KB, its thread included), the distinct topics per worker (a listener's
  connect takes 12–16 µs a topic, nearly all of it in the client library: 1,000,000 topics
  take 12–16 s, while a new stream on that worker gets a 503 after `CONNECT_TIMEOUT`; and
  when its subscription connection ends, the bus serves no one for about 1 µs a topic,
  publishes from every process included, which reaches `PUBLISH_TIMEOUT` at about
  2,000,000), the round trip to the bus (a connect waits for at most the `SUBSCRIBE` in
  flight and its own, then makes two reads on ten command connections, so a worker opens
  about 5 ÷ the round trip in seconds streams a second, 250 at 20 ms; a burst that needs
  longer than `CONNECT_TIMEOUT` gets 503 and reopens), and above all the **refresh load**, which sizes a deployment more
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
    queue: asyncio.Queue[str | object]  # topics that fired, or a marker; bounded (QUEUE_SIZE)

    async def close(self) -> None: ...
```

`publish` records the topic's time for `LAST_PUBLISHED_TTL` before it sends
([stream.md](stream.md#the-stream-view), catch-up order). A queue that overflows is
emptied and gets `REFRESH_ALL`. The markers are objects, not strings, so no topic can be
mistaken for one. `subscribe` raises when it can't subscribe (the bus unreachable or
stalled), and one that raises or is cancelled, as the stream view's `CONNECT_TIMEOUT` cancels it,
leaves no topic counted. `close()` never raises and may be called more than once: a
stream calls it on every way out, after `CLOSED` and while the bus is down too. The interface never assumes one bus connection per subscriber, which is
what lets one listener per process serve thousands of streams.

**Why:** [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md), [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md)

## The two backends

| Backend | Use | Shape |
|---|---|---|
| `django_live_fragments.backends.memory.MemoryBackend` (the default) | one process: development, tests | last-published times in a dict, each kept for `LAST_PUBLISHED_TTL` as on the bus, which a restart loses. So `last_gap()` is the moment the backend was created, less `CATCH_UP_MARGIN`: a `since` from before the process started gets `refresh-all`, and a page rendered after it doesn't (one process has no clock skew and no slow send to allow for). In `DEBUG` it logs a publish that reached no subscriber |
| `django_live_fragments.backends.pubsub.PubSubBackend` | more than one process | one listener task and one subscription connection per process, command connections for the reads and writes a subscribed connection refuses, and a sync publisher; none of them grows with the number of streams; the list below |

`PubSubBackend`:

- **subscribes** with refcounted `SUBSCRIBE`/`UNSUBSCRIBE`, and fans out to per-connection
  queues. One `SUBSCRIBE` is in flight at a time, and the next carries the topics of every
  connect that waited for it, so connects that arrive together share a round trip to the bus;
- **reconnects** after any exception in the listener, a dropped connection and a missed
  `PING` reply included: the first attempt at once, each next one after a random delay up
  to a bound that doubles from `RECONNECT_BACKOFF`'s first value to its cap
  ([settings.md](settings.md#module-constants)). An attempt under way when the bus
  returns fails within `PUBLISH_TIMEOUT` ([below](#pubsubbackend-and-its-client-libraries)),
  so **the listener is back at most the cap plus `PUBLISH_TIMEOUT` (7 s), plus one
  connect, after the bus is**. It logs the loss once and the
  reconnect once ([settings.md](settings.md#logging));
- **connects**, the first time and every time again, in this order: subscribes every
  topic it serves, in `SUBSCRIBE` commands of at most `SUBSCRIBE_BATCH` topics
  ([settings.md](settings.md#module-constants)), each sent once the bus has confirmed
  every topic of the one before; checks the bus's marker and
  records a gap if it is absent ([stream.md](stream.md#stream-lifecycle)), and after a
  reconnect records the last bus gap anyway; sends a `PING` at once and waits for its
  reply, which starts the confirmed time on this connection
  ([wire-format.md](wire-format.md#time)). Only then does any `subscribe` return, so the
  confirmed time always exists and never predates the connection, and
  after a reconnect does every connection get `refresh-all`. The bus queues all of one
  command's confirmations at once and closes the connection when they pass its
  `client-output-buffer-limit pubsub` (32 MB by default, about 480,000 topics), before
  sending the first; one `SUBSCRIBE` of every topic would fail every reconnect of such a
  listener the same way;
- **stops** only when its task is cancelled (its event loop closing, at shutdown or at the
  end of a test). It then puts `CLOSED` in every subscription's queue. The next
  `subscribe` starts a new listener, as does a `subscribe` on another event loop than the
  listener's;
- **publishes** through a fork-safe sync publisher (one client per pid): `SET … EX` +
  `PUBLISH` in one transaction ([wire-format.md](wire-format.md#frames));
- **sets no timeout and no retries on the subscription**, bounds its connect and checks its liveness itself, and puts a deadline
  on every other command ([below](#pubsubbackend-and-its-client-libraries)).

**One backend per process.** `get_backend()` builds it from the settings on first use, and
again after `LIVE_FRAGMENTS` changes (`override_settings` in a test).

With more than one worker process, `MemoryBackend` silently breaks: a publish in one
worker never reaches streams on another. No check can count worker processes, so a deploy
check warns whenever `MemoryBackend` is configured
([settings.md](settings.md#system-checks)).

**Why:** [one pub/sub backend](../decisions/2026-11-07-one-pubsub-backend.md), [the listener subscribes in batches](../decisions/2026-11-22-the-listener-subscribes-in-batches.md)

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
- **No eviction of the package's keys.** A `volatile-*` policy evicts only keys with an
  expiry, and every `lf:last:*` key has one; catch-up then misses those publishes. An
  `allkeys-*` policy can also evict the marker, `lf:alive`, which costs a needless
  `refresh-all`. Use
  `maxmemory-policy noeviction`, or enough memory that eviction never starts, and monitor
  the bus's memory: a full bus under `noeviction` refuses every publish, each logged as an
  `ERROR`, and their fragments stay stale until their topics are published again
  ([acceptance.md](acceptance.md#the-freshness-invariant), first exception).
- **No cluster mode.** Catch-up reads many keys in one `MGET`, which a Valkey or Redis
  Cluster refuses when the keys live on different nodes. A single server is supported.

## `PubSubBackend` and its client libraries

- **Extras:** `pip install django-htmx-live-fragments[valkey]` installs `valkey`, and
  `[redis]` installs `redis`. The docs lead with Valkey. Their minimums, `valkey` 6.2 and
  `redis` 8.1, are the oldest versions CI tests. A project pinned to an older `redis`
  installs `[valkey]`: it works with a Redis server and a `redis://` URL, and the two
  libraries can be installed side by side.
- **Picking the client:** `client_library` is `None` by default, which picks `valkey` if
  it's installed, else `redis`. To force one while both are installed, point `BACKEND` at
  a one-line subclass that sets `client_library = "valkey"` or `"redis"`. The backend
  imports the library when it is built, and raises `ImproperlyConfigured` naming the
  extra to install if it is missing. The system check E002 builds the backend, so a missing extra or an unusable
  `BACKEND_URL` fails `manage.py check`; its message never holds the URL
  ([settings.md](settings.md#system-checks)).
- **URLs:** `valkey://`, `valkeys://`, `redis://` and `rediss://` are all accepted; the
  scheme is rewritten for the client in use. `unix://` is passed on as it is, and any
  other scheme raises `ImproperlyConfigured`, naming the scheme it found and never the
  URL, which may carry the bus password.
- **The two clients' APIs are identical** (`valkey-py` is a fork of `redis-py`), so one
  backend serves both.
- `backends/pubsub.py` is the only module that imports either client library.

**The subscription connection sets `socket_timeout=None` and turns retries off**
(`retry=Retry(NoBackoff(), 0, supported_errors=())`), whichever library and constructor is
in use, because the listener must see every drop of it as an error, and sets both after
parsing `BACKEND_URL`:

- It idles by design, and both libraries can default the timeout to 5 s (`redis-py` 8
  always; `valkey-py` 6.1 and later for the asyncio client always, for the sync client
  when it is built with `from_url`). `valkey-py` then raises on a subscription quiet for
  5 s, and the listener would reconnect, and send `refresh-all`, every 5 s on a quiet
  site.
- `redis-py` built with its constructor (`Redis(host=…)`) retries by default: on a dropped
  subscription connection it reconnects and resubscribes by itself, so no gap is recorded,
  no `refresh-all` is sent, and the publishes made in between are lost.
- Even with no retries, `redis-py` reconnects a `PubSub` once more before it raises: the
  reconnect is the retry's failure handler, which a retry that handles no error never
  calls. A command that meets the dropped connection (an `UNSUBSCRIBE`, a stream's
  `SUBSCRIBE`) would otherwise reconnect it alongside the listener's own read, and leave
  the socket it opened unclosed.
- A `PubSub` that connects again, in either library, resubscribes every channel it knows in
  one `SUBSCRIBE`, and a send on a dropped connection connects it again. So the listener
  closes the `PubSub` that raised and connects on a new one; otherwise each drop leaves one
  more subscription connection open, and from about 480,000 topics the bus closes it at
  once, its one `SUBSCRIBE` being over the limit.
  A lost connection is closed apart from the next attempt, with a deadline of
  `PUBLISH_TIMEOUT`, so a close that waits for unsent data never holds the listener back.
- Both libraries' `from_url` let an option in the URL's query string win over a keyword
  argument, so `?socket_timeout=5` in `BACKEND_URL` would bring the timeout back.

**Every other bus command has a deadline**, because something waits for each one. A
command that fails at once with a connection error is sent once more on a new connection,
within the same deadline: servers with `timeout` set, and proxies, close command
connections that idle, and `redis-py`'s asyncio client fails the first command on such a
connection instead of reconnecting.

- A publish blocks the thread that committed (a request, a task) for at most
  `PUBLISH_TIMEOUT` in total: connecting, sending and waiting for the reply, the
  client library's retries included. Past that it fails, and `refresh()` logs it
  ([publishing.md](publishing.md)). Without a deadline, a stalled bus would hang every
  request that writes. Each wait is bounded by the time left when it starts, so a stalled
  bus, or an unreachable address, can't hold a publish past the deadline. What runs past
  it: on a path that answers, but slowly, a new connection's handshake (the client
  library's round trips before the first command) and a reply that arrives in pieces,
  each piece waiting up to the time left when the reply's wait began; a host name with
  several addresses, none answering, which the client library tries in turn, each with
  the time left when the connect began; and the lookup of any host name, which has no
  deadline. A `BACKEND_URL` with an IP address avoids the last two.
- A connect's subscribe and its reads (the last-published times and the last bus gap)
  share `CONNECT_TIMEOUT` ([stream.md](stream.md#the-stream-view)).
- Each step of the listener's connect (opening the subscription connection, the
  confirmations of its `SUBSCRIBE` commands, the check of the marker, the write of the last
  bus gap, the reply to its first `PING`) fails after `PUBLISH_TIMEOUT` and counts as a
  failed connect, and the listener tries again. The confirmations fail when none has
  arrived for `PUBLISH_TIMEOUT`, across all the batches, each batch's send included: their
  number grows with the topics, and a bus that keeps confirming is answering. With no socket timeout, a step on a path that
  drops traffic would otherwise wait forever, also after the path recovers. Since no
  `subscribe` returns before the marker has been checked, a connect that reads the gap
  reads it after it was written.

**With no timeout, the listener checks liveness itself.** A connection that stops
answering without closing (a stalled proxy, a half-open TCP connection) would otherwise
block it forever, and the libraries' `health_check_interval` sends a `PING` without a
deadline for the reply. So the listener sends `PING` every `LIVENESS_INTERVAL` and
reconnects when no reply arrives within it.

**Why:** [one pub/sub backend](../decisions/2026-11-07-one-pubsub-backend.md), [the listener subscribes in batches](../decisions/2026-11-22-the-listener-subscribes-in-batches.md)
