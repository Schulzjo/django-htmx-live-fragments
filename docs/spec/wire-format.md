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
  `str(key_type(key)) == key`. Any other exception from `key_type` is a bug, and
  propagates. So `abc` is malformed for `key_type = int`, and so are
  `007`, `1_000` and an upper-case UUID.
- A key that fails either check is **malformed**: the tag raises, the refresh view answers
  404, and the stream skips the ref.
- **The package doesn't know whether a fragment expects a key**, so a ref that omits or
  adds one is not malformed, and `allowed()` decides. A ref or refresh URL without a key
  builds the instance with `self.key = None`, and `key_type` is not consulted. One with
  a key reaches a fragment that takes none as `self.key`, which it ignores.
- A ref's refresh URL is `/_live/f/<name>/` or `/_live/f/<name>/<key>/`, under wherever
  the project includes `django_live_fragments.urls`.

**Why:** [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md), [a keyed fragment declares its key type](../decisions/2026-11-07-a-keyed-fragment-declares-its-key-type.md)

## Frames

| Hop | Payload |
|---|---|
| publisher → bus | `SET lf:last:<h> <ms> EX <LAST_PUBLISHED_TTL>`, then `PUBLISH lf:<h> <ms>`, in one pipeline, in that order; `<h>` = `sha256(topic)[:32]` keeps names bounded and safe. The channel is the message; the `<ms>` payload is for anyone watching the bus, and the package never reads it |
| listener → bus, on every connect | `GET lf:alive`: the marker of a bus that still has its data. If it is absent, the listener records a gap, then `SET lf:alive 1` with no expiry, in that order ([stream.md](stream.md#stream-lifecycle)) |
| listener → bus, after reconnecting, or when the marker was absent | `SET lf:gap <ms> EX <LAST_PUBLISHED_TTL>`: the last bus gap ([stream.md](stream.md#stream-lifecycle)) |
| listener ↔ bus | `PING` every 10 s on the subscription connection; no reply within 10 s means the connection is dead ([backends.md](backends.md#the-two-backends)) |
| browser → server | `GET /_live/stream/?f=<ref>&f=<ref>…&since=<ms>`, under 6,000 bytes, plus `&dropped=<n>` when refs didn't fit ([stream.md](stream.md#limits-on-the-connect-path)), and `Last-Event-ID: <ms>` on EventSource's own retries; and `GET /_live/f/<name>[/<key>]/` |
| refresh view → browser | the wrapper with 200, or an empty 403 or 404, each with the header `LF-Response: 1` ([fragments.md](fragments.md#the-refresh-view)) |
| stream → browser | first frame: `retry: <ms>` `id: <ms>` `event: heartbeat` `data:`, with `retry` randomised between 1,000 and 10,000 |
| | `id: <ms>` `event: heartbeat` `data:` every `HEARTBEAT_SECONDS` |
| | `id: <ms>` `event: refresh` `data: ["chat.messages:2", "orders.table"]` |
| | `id: <ms>` `event: refresh-all` `data:` (only when catch-up is impossible, [stream.md](stream.md#stream-lifecycle)) |
| | `id: <ms>` `event: rotate` `data:` (planned rotation) |
| | `event: warning` `data: {"dropped_refs": 37, "failed_refs": ["chat.messages:2"], "skipped_refs": ["chat.messages:9"]}` |

`event: warning` is sent once, before the catch-up frame, so the client knows which refs
are unsubscribed before it fetches them. Each key is present only when it has something to
report:

- `dropped_refs`: the number of refs over the limit
  ([stream.md](stream.md#limits-on-the-connect-path));
- `failed_refs`: the refs whose server code raised;
- `skipped_refs`: the refs the stream skipped ([stream.md](stream.md#the-stream-view)).

Topics never appear on the stream; the server translates them into refs. A connect's
first `refresh` frame is its catch-up: the refs published since `since`, and every ref the
stream skipped or that raised ([stream.md](stream.md#the-stream-view)). It is omitted when
there are none.

**Every event has a `data:` line**, empty when there is nothing to say: SSE never
dispatches an event without data, so a bare `event: rotate` would never reach the client.
**Every event the client may resume from has an `id`**, heartbeats included: a frame with
only an `id` updates EventSource's internal `Last-Event-ID` but dispatches nothing, so the
script could never read it ([client.md](client.md#reconnecting), "since").

**Why:** [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md), [SSE only](../decisions/2026-11-07-sse-only.md)

## Time

An `id` claims that everything published before that moment, to the topics of every ref
the stream didn't skip, has reached the browser, live or through catch-up. A skipped ref
is outside the claim: the client's fetch of it removes it or brings it back
([client.md](client.md#unsubscribed-refs), "skipped refs"). So an id is never later than
what the stream can vouch for:

- **While every such ref is subscribed**, the id is the worker's **confirmed time**: when
  the listener sent the last `PING` the bus answered. The bus handles commands in order,
  so every publish it handled before that `PING` reached the listener before the reply.
  Heartbeats carry it, so ids advance on a quiet page. While the bus doesn't answer, the
  confirmed time stops, and so do the ids of every stream on that worker; a stream that
  reconnects resumes from before the stall. With `MemoryBackend` there is no bus, and the
  confirmed time is the current time.
- **While a ref is unsubscribed because its code raised at connect**, every frame repeats
  the **first frame's id** ([stream.md](stream.md#the-stream-view)). Publishes to that
  ref's topics never reach the stream, so a later id would claim publishes it never
  delivered; the client's fetch of the ref reads the database
  after that moment, so the next connect's catch-up covers whatever the fetch didn't show.

All times are server clocks, in milliseconds. The publisher's and the web worker's clocks
may differ, so catch-up looks back an extra `CATCH_UP_MARGIN` (5 s, a module
constant). A publish is stamped by its publisher before it is sent, and the send may take
up to `PUBLISH_TIMEOUT` (2 s), so the margin is that plus 3 s for the clocks: hosts must
agree within 3 s, which NTP keeps with room to spare. Both comparisons subtract it from `since`: a topic is caught
up when its last-published time is later than `since − CATCH_UP_MARGIN`, and the connect
gets `refresh-all` when the last bus gap is. An extra refresh is harmless; a missed one is
not.

`LAST_PUBLISHED_TTL` is 1 hour, a module constant. A `since` older than that gets
`refresh-all`.

**Why:** [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md), [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md), [a raising ref is retried with backoff](../decisions/2026-11-07-a-raising-ref-is-retried-with-backoff.md)
