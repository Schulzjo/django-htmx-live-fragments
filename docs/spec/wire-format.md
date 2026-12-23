# Wire format

## Refs and keys

- A **ref** is `name` or `name:key`.
- A **name** matches `[a-z0-9_]+(\.[a-z0-9_]+)*`, checked when the class is defined.
- A **key** is `str(value)` of the tag's `key` and must match `[A-Za-z0-9_-]{1,64}`, so it
  survives a URL path segment and the `:` separator; integer, UUID and slug primary keys
  all fit. It is never normalised, so the browser sends back exactly the string
  `self.key` holds. A `key` that resolves to `None` is malformed, like an empty one: an
  unkeyed fragment omits `key`, so `None` is an unsaved object or a mistyped variable.
- A key must also round-trip through its fragment's `key_type`: `key_type(key)` returns
  without raising `ValueError`, `TypeError` or `ValidationError`, and
  `str(key_type(key)) == key`. Any other exception from `key_type` is a bug: the
  refresh view lets it propagate, and the stream counts the ref as raising
  ([stream.md](stream.md#the-stream-view)). So `abc` is malformed for `key_type = int`, and so are
  `007`, `1_000` and an upper-case UUID.
- A key that fails either check is **malformed**: the tag raises, the refresh view answers
  404, and the stream skips the ref.
- **A fragment that sets `key_type` is keyed**, and a missing key is malformed for it like a
  key of the wrong type: in a ref, a refresh URL or the tag. It sets `key_type` when its
  class or a base of it below `LiveFragment` assigns one, `str` included. `key_type` is not
  called for a missing key.
- For a fragment that sets none, the package doesn't know whether it expects a key, so
  `allowed()` decides. A ref or refresh URL without a key builds the instance with
  `self.key = None`, and one with a key reaches a fragment that takes none as `self.key`,
  which it ignores.
- A ref's refresh URL is `/_live/f/<name>/` or `/_live/f/<name>/<key>/`, under wherever
  the project includes `django_live_fragments.urls`.

**Why:** [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md), [a keyed fragment declares its key type](../decisions/2026-11-07-a-keyed-fragment-declares-its-key-type.md)

## Frames

| Hop | Payload |
|---|---|
| publisher → bus | `SET lf:last:<h> <ms> EX <LAST_PUBLISHED_TTL>`, then `PUBLISH lf:<h> <ms>`, in one `MULTI` transaction, in that order, so a bus that refuses the `SET` publishes nothing either; `<h>` = `sha256(topic.encode("utf-8")).hexdigest()[:32]` keeps names bounded and safe. The channel is the message; the `<ms>` payload is for anyone watching the bus, and the package never reads it |
| listener → bus, on every connect | `GET lf:alive`: the marker of a bus that still has its data. If it is absent, the listener records a gap, then `SET lf:alive 1` with no expiry, in that order ([stream.md](stream.md#stream-lifecycle)) |
| listener → bus, after reconnecting, or when the marker was absent | `SET lf:gap <ms> EX <LAST_PUBLISHED_TTL>`: the last bus gap ([stream.md](stream.md#stream-lifecycle)) |
| listener ↔ bus | `PING` every `LIVENESS_INTERVAL` on the subscription connection; no reply within it means the connection is dead ([backends.md](backends.md#pubsubbackend-and-its-client-libraries)) |
| browser → server | `GET /_live/stream/?f=<ref>&f=<ref>…&since=<ms>`, with `&dropped=<n>` when refs didn't fit, all within `URL_BUDGET` ([stream.md](stream.md#limits-on-the-connect-path)), and `Last-Event-ID: <ms>` on EventSource's own retries; and `GET /_live/f/<name>[/<key>]/` |
| refresh view → browser | the wrapper with 200, or an empty 403 or 404, each with the header `LF-Response: 1` ([fragments.md](fragments.md#the-refresh-view)) |
| stream → browser | first frame: `retry: <ms>` `id: <since>` `event: heartbeat` `data:`, with `retry` randomised between 1,000 and 10,000, and the connect's own `since` as its id ([time](#time)) |
| | `id: <ms>` `event: heartbeat` `data:` every `HEARTBEAT_SECONDS` |
| | `id: <ms>` `event: refresh` `data: ["chat.messages:2", "orders.table"]` |
| | `id: <ms>` `event: refresh-all` `data:` (only when catch-up is impossible, [stream.md](stream.md#stream-lifecycle)) |
| | `id: <ms>` `event: rotate` `data:` (planned rotation) |
| | `event: warning` `data: {"dropped_refs": 37, "failed_refs": ["chat.messages:2"], "skipped_refs": ["chat.messages:9"]}` |

`event: warning` is sent at most once, before the catch-up frame, so the client knows
which refs are unsubscribed before it fetches them, and only when it has something to
report: a connect without one reported nothing. Each key is present only when it has a
value:

- `dropped_refs`: the number of refs over `MAX_REFS`
  ([stream.md](stream.md#limits-on-the-connect-path)); the refs the client left out
  (`dropped`) are only logged;
- `failed_refs`: the refs whose server code raised;
- `skipped_refs`: the refs the stream skipped ([stream.md](stream.md#the-stream-view)).

A connect's first `refresh` frame is its catch-up: the refs published since `since`, and every ref the
stream skipped or that raised ([stream.md](stream.md#the-stream-view)). It is omitted when
there are none. When catch-up is impossible, `refresh-all` takes its place, and covers
the skipped and failed refs too: the client refreshes every ref on the page
([client.md](client.md#refreshing), "fan-out").

A time read back from `lf:last:<h>` or `lf:gap` that isn't 1 to 15 ASCII digits is read as
the time of the read, and logged as a `WARNING` naming the key. The topic then counts as
just published, and a gap makes catch-up impossible. A corrupt key costs refreshes and
never refuses a connect.

**Every event has a `data:` line**, empty when there is nothing to say: SSE never
dispatches an event without data, so a bare `event: rotate` would never reach the client.
**Every event the client may resume from has an `id`**, heartbeats included: a frame with
only an `id` dispatches nothing, so the script could never read it ([client.md](client.md#reconnecting), "since").

**Why:** [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md), [SSE only](../decisions/2026-11-07-sse-only.md)

## Time

An `id` claims that everything published before that moment, to the topics of every ref
the stream didn't skip, has reached the browser, live or through catch-up. A skipped ref
is outside the claim: the client's fetch of it removes it or brings it back
([client.md](client.md#unsubscribed-refs), "skipped refs"). So an id is never later than
what the stream can vouch for:

- **The first frame** comes before the warning and catch-up frames, so it can vouch for
  nothing the browser didn't already have: its id is the connect's `since`, or `0` when
  `since` is missing or malformed (catch-up is then impossible,
  [stream.md](stream.md#stream-lifecycle)). A stream that ends before its
  catch-up frame arrives resumes from where this one started, whether EventSource retries
  it or the client replaces it ([client.md](client.md#reconnecting), "the last `id`").
- **While every such ref is subscribed**, every later id is the worker's **confirmed time**: when
  the listener sent the last `PING` the bus answered. The bus handles commands in order,
  so every publish it handled before that `PING` reached the listener before the reply.
  A stream takes its first value when its subscription goes live, while its queue is new
  and empty. From its catch-up frame on, it takes a new value only while its queue is
  empty and puts the value it last took on every frame: what reached the listener before
  that reply has then been written, so an id never covers a topic still waiting in the
  queue, and the ids of a stream working through a backlog stand still. The value always
  exists and never predates the listener's current connection
  ([backends.md](backends.md#the-two-backends), "connects"). The listener sends a `PING`
  every `LIVENESS_INTERVAL`, so on a healthy worker **an id lags the clock by up to
  `LIVENESS_INTERVAL`**. Heartbeats carry it, so ids advance on a quiet page. While the bus doesn't answer, the
  confirmed time stops, and so do the ids of every stream on that worker; a stream that
  reconnects resumes from before the stall. With `MemoryBackend` there is no bus, and the
  confirmed time is the current time.
- **While a ref is unsubscribed because its code raised at connect**, every later frame
  repeats the **connect's confirmed time**, the first value the stream took
  ([stream.md](stream.md#the-stream-view)). Publishes to that
  ref's topics never reach the stream, so a later id would claim publishes it never
  delivered; the client's fetch of the ref reads the database
  after that moment, so the next connect's catch-up covers whatever the fetch didn't show.

All times are server clocks, in milliseconds. The publisher's and the web worker's clocks
may differ, so catch-up looks back an extra `CATCH_UP_MARGIN`
([settings.md](settings.md#module-constants)). A publish is stamped by its publisher before it is sent, and the send may take
up to `PUBLISH_TIMEOUT`, so the margin is that plus 3 s for the clocks: hosts must
agree within 3 s, which NTP keeps with room to spare. All three comparisons subtract it from `since`: a topic is caught
up when its last-published time is later than `since − CATCH_UP_MARGIN`, and the connect
gets `refresh-all` when the last bus gap is, or when `since − CATCH_UP_MARGIN` is older
than `LAST_PUBLISHED_TTL`: a time stamped in the margin expires `LAST_PUBLISHED_TTL` after
its stamp, before one stamped at `since` would. An extra refresh is harmless; a missed one
is not.

`LAST_PUBLISHED_TTL` bounds how far back catch-up reaches
([stream.md](stream.md#stream-lifecycle), "catch-up is impossible").

**Why:** [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md), [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md), [a raising ref is retried with backoff](../decisions/2026-11-07-a-raising-ref-is-retried-with-backoff.md)
