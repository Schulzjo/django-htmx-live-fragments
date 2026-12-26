# The stream

One server-sent-events stream per page, never one per fragment: per-fragment streams
would use up the browser's connections per origin
([backends.md](backends.md#what-a-backend-does), "the limits") and leave none for the
refreshes they trigger.

## The stream view

`GET /_live/stream/?f=<ref>&f=<ref>…&since=<ms>[&dropped=<n>]`
([wire-format.md](wire-format.md#frames)).

- An async view. Parsing refs, building instances, `allowed()` and `refresh_on()` run in
  one `sync_to_async` call, because `request.user` loads the session lazily and touching
  it in async code raises `SynchronousOnlyOperation`. That call closes the database
  connections it opened, and the response body closes the request's connections again as
  its first step: middleware's response phase runs between the two and may open one
  (`SessionMiddleware` saves a modified session, and every session under
  `SESSION_SAVE_EVERY_REQUEST`), which Django would keep until the stream ends. So an
  open stream holds none. Neither closes a connection that is inside a transaction. The view
  runs in none of its own, so such a transaction is the caller's, a Django `TestCase` or
  pytest-django's `django_db` around the test client, and closing its connection would break
  it. One that a middleware holds around the view is closed by the body, which runs after the
  middleware has left it.
- **Every instance of one connect gets the same `request` object**, so fragments can share
  a lookup by keeping it there
  ([recipes.md](recipes.md#pattern-b-a-live-container-with-live-items), "what a stream
  connect costs").
- It serves anonymous users and is marked `login_not_required`, so Django's
  `LoginRequiredMiddleware` doesn't redirect it. Whether a fragment is visible is
  `allowed()`'s decision, never the stream's.
- It is exempt from `ATOMIC_REQUESTS` for every database alias
  (`transaction.non_atomic_requests`). Django refuses to wrap an async view in a
  transaction and raises `RuntimeError` instead, and a stream must not hold one open
  anyway. The refresh view is a sync view and runs inside the request's transaction like
  any other.
- Under WSGI the view raises `ImproperlyConfigured`, naming the requirement: a WSGI
  server would consume the stream to its end before sending a byte, so the page would
  render and never update, with no error. Django's sync test client counts as WSGI; a
  test of the stream uses `AsyncClient`.
- A connect with no `f` answers 400: the client never sends one, since a page with no
  fragments opens no stream. A connect whose refs are all skipped is an ordinary stream,
  and the client removes them as for any skipped ref (below).
- A ref with an unknown name, a malformed key
  ([wire-format.md](wire-format.md#refs-and-keys)) or a false `allowed()` is **skipped**,
  so a forged list can only shrink the subscription ([security.md](security.md)). The
  stream still sends the client to fetch it, and names it in the warning:
  - in the catch-up `refresh` frame, or the `refresh-all` that replaces it
    ([wire-format.md](wire-format.md#frames)), so the client re-fetches it, gets 403 or 404, and
    removes the fragment: the page keeps no fragment that nothing will refresh;
  - in `event: warning`, as `skipped_refs`, so the client can subscribe it if `allowed()`
    has turned true by the time of that fetch
    ([client.md](client.md#unsubscribed-refs), "skipped refs").
- A ref whose server code *raises* may have hit a passing database error, so it isn't just
  skipped. That is `allowed()` or `refresh_on()` raising, its `key_type` raising anything
  but the three exceptions of a malformed key ([wire-format.md](wire-format.md#refs-and-keys)),
  or `refresh_on()` returning anything but a list or tuple of strings (a bare string
  would subscribe its characters). It is logged at `ERROR` with the traceback, or naming
  the fragment and the type returned, the other refs are subscribed as usual, and the
  stream stays open. Then:
  - the ref is named in the catch-up `refresh` frame, or covered by the `refresh-all` that
    replaces it, so the client fetches it at once
    through the refresh view (a 5xx marks it stale, as for any failed refresh);
  - `event: warning` names it in `failed_refs`, and the client retries it with a handover
    after a growing delay ([client.md](client.md#unsubscribed-refs), "failed refs");
  - the stream **holds its id**: every frame after the first carries the connect's
    confirmed time ([wire-format.md](wire-format.md#time)).

  A fragment that always raises costs each page one connect and one `ERROR` line per
  retry of the handover, at the client's backoff; if its refresh fails too, that is
  retried as any failed refresh ([client.md](client.md#results), "failure").
- **`since`** is the `Last-Event-ID` header if present, else `?since=`. EventSource's
  retries repeat the original URL and add the header, so the header is the newer of the
  two. Both are milliseconds, written as 1 to 15 ASCII digits (`[0-9]{1,15}`); a missing
  or malformed value makes catch-up impossible ([below](#stream-lifecycle)).
- The subscription is live before the first byte of the response, and is closed however
  the connect ends: a 503, an exception, or a client that leaves while middleware's
  response phase runs. In that last case Django drops the response without starting its
  body or calling `response.close()`, so the close can't live only in the body. If subscribing and
  reading the catch-up times fail, or take longer than `CONNECT_TIMEOUT` together, because the bus is
  unreachable or stalled, the view answers 503, logs why ([settings.md](settings.md#logging)), and the client reopens with its backoff
  ([client.md](client.md#reconnecting), "refused stream").
- The loop is `await asyncio.wait_for(subscription.queue.get(), timeout)`, where the
  timeout is `HEARTBEAT_SECONDS`, or less when the rotation or the stream's end comes
  sooner; cancelling `queue.get()` is safe.
- **Catch-up order:** subscribe first, then read the last-published times. The publisher
  records the time *before* it publishes ([wire-format.md](wire-format.md#frames)), so
  every publish is seen by the read, delivered live, or both; never neither.
- **While the listener reconnects to the bus, streams stay open**, and each gets
  `refresh-all` once it has subscribed every topic again
  ([backends.md](backends.md#the-two-backends), "connects"). If the listener stops, it
  closes every subscription; the stream reads the `CLOSED` marker
  ([backends.md](backends.md#interface)) and ends, so the browser reconnects, and its
  connect starts a new listener. A stream never keeps sending heartbeats over a dead subscription.
- Response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`,
  `X-Accel-Buffering: no` and `Content-Encoding: identity`. The last keeps Django's
  `GZipMiddleware` away from the stream: it compresses any streaming response that names
  no encoding, and on Django 6.0 it does so without flushing, so the stream would open
  and no frame would leave the server.

**Why:** [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md), [SSE only](../decisions/2026-11-07-sse-only.md), [skipped refs are refreshed](../decisions/2026-11-07-skipped-refs-are-refreshed.md), [a raising ref is retried with backoff](../decisions/2026-11-07-a-raising-ref-is-retried-with-backoff.md), [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md)

## Stream lifecycle

Every connect sends **`since`**, the oldest moment the client can't vouch for. The stream
refreshes only the refs whose topics were published after `since` minus
`CATCH_UP_MARGIN`, and the refs it skipped or that raised: usually none.

| Event | `since` is | Client | What gets refreshed |
|---|---|---|---|
| First connect | the smallest `data-lf-at` on the page | open the stream | refs published since the page's request started |
| **Unplanned drop** (network, worker crash) | `Last-Event-ID`, sent by EventSource on retry | native retry, after the server-sent randomised `retry:` | refs published since the last event before the drop |
| **Silent drop** (the connection died and the browser never saw it close) | the last `id` † | close it and open a new stream once nothing has arrived for too long ([client.md](client.md#reconnecting), "silent stream"); the same for a connect that hasn't opened | refs published since that event |
| **Stream refused** (any non-200, such as a proxy's 502 during a deploy) | the last `id` † | reopen after a random, growing delay | refs published since that event |
| **Planned rotation** (`STREAM_MAX_AGE`, [randomised](settings.md#settings)) | the last `id`, kept recent by heartbeats † | the handover: open a new stream, wait for its `open`, then close the old one | refs published shortly before the `rotate` frame, again: the old stream covered every topic until the new one was live (every row that resumes from an `id`, below) |
| **Fragment set changed** (any DOM change added or removed a fragment: a swap, `hx-boost` navigation) | the smallest `data-lf-at` among the new elements \*; the last `id` if fragments were only removed | the handover | refs published since the new elements were rendered or since the last `id`, whichever is older |
| **A ref raised at connect** (reported in `failed_refs`) | the held id: the old stream's confirmed time at connect | the handover, after a random, growing delay, or soon after the ref's refresh recovers | refs published since the old stream connected, and the failed refs again if they still raise |
| **A skipped ref came back** (named in `skipped_refs`, and its refresh got a 200) | the swapped-in element's `data-lf-at` \* | the handover, after a random, growing delay | refs published since that refresh was fetched |
| htmx history restore (back button under `hx-boost`) | the restored elements' `data-lf-at` \* | the handover, even when the fragment set is the same | whatever changed since that old render |
| **Back/forward cache restore** (DOM unchanged; the stream was closed on `pagehide`) | the last `id` † | open a new stream on `pageshow` | refs published while the page was cached |
| Server shutdown | — | as for an unplanned drop | as for an unplanned drop |
| Page navigation | — | close the stream on `pagehide`, never as an error | — |
| Catch-up impossible | — | — | **everything** (`event: refresh-all`) |

- **\* Or the old stream's last `id`, whichever is older, while an element from before
  the change remains on the page:** an open stream hasn't necessarily delivered
  everything up to now. The client's rules for `since` and for
  each row are in [client.md](client.md#reconnecting) and
  [client.md](client.md#unsubscribed-refs).
- **† While an element on the page is new, `since` is as for a changed fragment set
  (\*).** An element stays new until a stream whose URL was built while it was on the
  page has opened, so `since` still reaches back to the elements of a refused handover, or
  to a skipped ref that came back and waits for its handover.
- **Every row that resumes from an `id` also refreshes some refs again.** Catch-up
  subtracts `CATCH_UP_MARGIN` from `since`, and an id lags the clock by up to
  `LIVENESS_INTERVAL` ([wire-format.md](wire-format.md#time)), so such a connect also
  refreshes the refs published in the `LIVENESS_INTERVAL` + `CATCH_UP_MARGIN` (15 s) before
  the event whose id it resumes from; a first connect also refreshes those published in the
  `CATCH_UP_MARGIN` before the page's request. Extra refreshes, never missed ones.
- **Planned rotation:** the server sends `event: rotate`, goes on delivering, heartbeats
  included, and closes the stream 10 s later if the client hasn't.
- **Server shutdown:** the server must close open streams when it stops (uvicorn:
  `--timeout-graceful-shutdown`, 5 s say), or a stopping worker waits for streams that
  never end until it is killed.
- **Catch-up is impossible**, and the stream sends `refresh-all`, when the bus listener
  reconnected (for the streams it serves); when `since` is missing or malformed, or, less
  `CATCH_UP_MARGIN`, is older than `LAST_PUBLISHED_TTL` or earlier than the last bus gap
  ([wire-format.md](wire-format.md#time)); or when a queue overflowed. This is the whole
  list.

**A bus outage can't be caught up from:** a publish made while the bus was unreachable
recorded no time. Streams open when the listener reconnects get `refresh-all` from it. A
stream that ended during the outage may reconnect later, on any worker, so a reconnecting
listener records the **last bus gap** ([wire-format.md](wire-format.md#frames)), and a
connect from before it can't be caught up (above). A gap
is the time the listener writes it, after the bus answers again, never the moment the
connection was lost: a page rendered during the outage must count as older than the gap.

**A bus that lost its data may have no listener to notice.** After a restart of the whole
stack, or of a bus without persistence while no stream was open, no listener reconnects,
and the last-published times are gone: a tab that resumes would catch up from nothing. So
the bus holds a marker with no expiry, `lf:alive`, and every listener checks it when it
connects, for the first time or again. If the marker is absent, the listener records a
gap and then sets the marker. The gap is written first, so a listener that finds the
marker finds the gap too, and two listeners that both find it absent both write the gap.
A project's first connect ever pays one `refresh-all` for it.

That wave is the price of keeping no log; the
client's spread ([client.md](client.md#refreshing), "fan-out") pays it. A stall on one worker's
own bus connection doesn't rely on the gap: its ids stop at the worker's confirmed time
([wire-format.md](wire-format.md#time)), so a stream that drops during the stall resumes
from before it, even when it reconnects before the stalled listener does. That listener
still records a gap when it reconnects, because it can't tell a stall from an outage: like
an outage's, its gap sends `refresh-all` to every connect from before it, on any worker.

**The handover order is load-bearing.** Closing the old stream before the new one is live
opens a window in which a publish reaches neither. Catch-up would repair that, but only by
refreshing; the handover avoids the refresh.

A handover that adds elements still resumes from the old stream's last `id` when that is
older than the new elements and an element from before the change remains, because only
that id says what the old stream delivered
([client.md](client.md#reconnecting), "since"). A handover whose new stream is refused
leaves its elements covered by no stream, so the reopen resumes from them as the
handover would have.

Revocation is in [security.md](security.md#trust-model).

**Why:** [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md), [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md)

## Limits on the connect path

- At most **`MAX_REFS` refs per connection** ([settings.md](settings.md#module-constants)),
  which bounds the work a connect does. Duplicate refs count once.
- **The URL stays within `URL_BUDGET`**
  ([settings.md](settings.md#module-constants)). The client stops adding refs, in DOM order, before
  the encoded URL would exceed it ([client.md](client.md#subscribing), "refs"), so it fits the
  default request-line limits of nginx and Apache (8 KB). The ref cap binds first
  while a ref encodes to about 29 bytes or fewer (`&f=`, the name, `%3A` and the key:
  `chat.messages` with a 6-digit key is 25); longer refs hit the budget first, UUID keys
  at about 100 refs. A refused URL would
  never reach Django, so only the client can enforce this.
- **Over either limit, refuse loudly.** Over the cap, the stream subscribes to the first
  `MAX_REFS`, sends `event: warning` with the number dropped, and logs a warning on the server;
  the client logs it with `console.error`. Over the budget, the client logs the refs it
  left out with `console.error` and sends their number as `dropped=<n>`; the stream view
  validates it in the format of `since` ([above](#the-stream-view)), ignores it otherwise, and includes it in the
  same server warning. A silently partial subscription would leave a fragment that
  renders and never updates. A page with this many live fragments should make the list
  one fragment, not each row ([recipes.md](recipes.md#live-lists), pattern A).

**Why:** [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md), [the client keeps the stream URL short](../decisions/2026-11-07-the-client-keeps-the-stream-url-short.md)
