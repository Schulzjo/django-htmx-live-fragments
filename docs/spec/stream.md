# The stream

One server-sent-events stream per page, never one per fragment: browsers allow about six
HTTP/1.1 connections per origin, shared across tabs, and per-fragment streams would leave
none for the refreshes they trigger.

## The stream view

`GET /_live/stream/?f=<ref>&f=<ref>…&since=<ms>[&dropped=<n>]`
([wire-format.md](wire-format.md#frames)).

- An async view. Parsing refs, building instances, `allowed()` and `refresh_on()` run in
  one `sync_to_async` call, because `request.user` loads the session lazily and touching
  it in async code raises `SynchronousOnlyOperation`. That call closes the database
  connections it opened, so an open stream holds none.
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
  fragments opens no stream. A connect whose refs are all skipped is an ordinary stream:
  its warning and catch-up frames are how the client removes them.
- A ref with an unknown name, a malformed key
  ([wire-format.md](wire-format.md#refs-and-keys)) or a false `allowed()` is **skipped**,
  so a forged list can only shrink the subscription ([security.md](security.md)). The
  stream still names it twice:
  - in the catch-up `refresh` frame, so the client re-fetches it, gets 403 or 404, and
    removes the fragment: the page keeps no fragment that nothing will refresh;
  - in `event: warning`, as `skipped_refs`, so the client can subscribe it if `allowed()`
    has turned true by the time of that fetch
    ([client.md](client.md#unsubscribed-refs), "skipped refs").
- A ref whose `allowed()` or `refresh_on()` *raises* may have hit a passing database error,
  so it isn't just skipped. It is logged at `ERROR` with the traceback, the other refs are
  subscribed as usual, and the stream stays open. Then:
  - the ref is named in the catch-up `refresh` frame, so the client fetches it at once
    through the refresh view (a 5xx marks it stale, as for any failed refresh);
  - `event: warning` names it in `failed_refs`, and the client retries it with a handover
    after a growing delay ([client.md](client.md#unsubscribed-refs), "failed refs");
  - the stream **holds its id**: every frame carries the first frame's
    ([wire-format.md](wire-format.md#time)).

  A fragment that always raises costs each page one connect, one `ERROR` line and one
  failed fetch per retry, slowing to one every 5 minutes, and shows `data-lf-stale`.
- **`since`** is the `Last-Event-ID` header if present, else `?since=`. EventSource's
  retries repeat the original URL and add the header, so the header is the newer of the
  two. Both are non-negative integer milliseconds; a missing or malformed value gets
  `refresh-all`.
- The subscription is live before the first byte of the response. If subscribing and
  reading the catch-up times take more than 5 s together, because the bus is unreachable
  or stalled, the view answers 503 and the client reopens with its backoff
  ([client.md](client.md#reconnecting), "refused stream").
- The loop is `await asyncio.wait_for(subscription.queue.get(), HEARTBEAT_SECONDS)`;
  cancelling `queue.get()` is safe.
- **Catch-up order:** subscribe first, then read the last-published times. The publisher
  records the time *before* it publishes ([wire-format.md](wire-format.md#frames)), so
  every publish is seen by the read, delivered live, or both; never neither.
- **While the listener reconnects to the bus, streams stay open**, and each gets
  `refresh-all` once it is back. If the listener stops, it closes every subscription; the
  stream reads the `CLOSED` marker ([backends.md](backends.md#interface)) and ends, so the
  browser reconnects. A stream never keeps sending heartbeats over a dead subscription.
- Response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`,
  `X-Accel-Buffering: no`.

**Why:** [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md), [SSE only](../decisions/2026-11-07-sse-only.md), [skipped refs are refreshed](../decisions/2026-11-07-skipped-refs-are-refreshed.md), [a raising ref is retried with backoff](../decisions/2026-11-07-a-raising-ref-is-retried-with-backoff.md), [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md)

## Stream lifecycle

Every connect sends **`since`**, the oldest moment the client can't vouch for. The stream
refreshes only the refs whose topics were published after `since` minus
`CATCH_UP_MARGIN`, and the refs it skipped or that raised: usually none.

| Event | `since` is | Client | What gets refreshed |
|---|---|---|---|
| First connect | the smallest `data-lf-at` on the page | open the stream | refs published since the page's request started |
| **Unplanned drop** (network, worker crash) | `Last-Event-ID`, sent by EventSource on retry | native retry, after the server-sent randomised `retry:` | refs published while disconnected |
| **Stream refused** (any non-200, such as a proxy's 502 during a deploy) | the last `id` received | reopen after a random, growing delay | refs published since that event |
| **Planned rotation** (`STREAM_MAX_AGE`, randomised ±20%) | the last `id`, kept recent by heartbeats | the handover: open a new stream, wait for its `open`, then close the old one | nothing in practice: the old stream covered every topic until the new one was live |
| **Fragment set changed** (any DOM change added or removed a fragment: a swap, `hx-boost` navigation) | the smallest `data-lf-at` among the new elements \*; the last `id` if fragments were only removed | the handover | refs published since the new elements were rendered, or since the last `id` |
| **A ref raised at connect** (reported in `failed_refs`) | the held id: the old stream's first frame's | the handover, after a random, growing delay, or soon after the ref's refresh recovers | refs published since the old stream connected, and the failed refs again if they still raise |
| **A skipped ref came back** (named in `skipped_refs`, and its refresh got a 200) | the swapped-in element's `data-lf-at` \* | the handover, after a random, growing delay | refs published since that refresh was fetched |
| htmx history restore (back button under `hx-boost`) | the restored elements' `data-lf-at` \* | the handover, even when the fragment set is the same | whatever changed since that old render |
| **Back/forward cache restore** (DOM unchanged; the stream was closed on `pagehide`) | the last `id` received | open a new stream on `pageshow` | refs published while the page was cached |
| Server shutdown | — | as for an unplanned drop | as for an unplanned drop |
| Page navigation | — | close the stream on `pagehide`, never as an error | — |
| Catch-up impossible | — | — | **everything** (`event: refresh-all`) |

- **\* When the old stream can't vouch for the present**, because it isn't open or holds
  its id, `since` is the older of that value and the old stream's last `id`. The client's
  rules for `since` and for each row are in [client.md](client.md#reconnecting) and
  [client.md](client.md#unsubscribed-refs).
- **Planned rotation:** the server sends `event: rotate`, and closes the stream 10 s later
  if the client hasn't.
- **Server shutdown:** the server must close open streams when it stops (uvicorn:
  `--timeout-graceful-shutdown`, 5 s say), or a stopping worker waits for streams that
  never end until it is killed.
- **Catch-up is impossible** when the bus listener reconnected (for the streams it
  serves); when `since` is missing, malformed, or older than the last bus gap or
  `LAST_PUBLISHED_TTL`; or when a queue overflowed.

**A bus outage can't be caught up from:** a publish made while the bus was unreachable
recorded no time. Streams open when the listener reconnects get `refresh-all` from it. A
stream that ended during the outage may reconnect later, on any worker, so a reconnecting
listener records the moment as the **last bus gap**
([wire-format.md](wire-format.md#frames)), and a connect gets `refresh-all` when
`since − CATCH_UP_MARGIN` is earlier than the gap. The margin widens the test, so a
`since` up to 5 s after the gap still gets `refresh-all`.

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
own bus connection needs no gap: its ids stop at the worker's confirmed time
([wire-format.md](wire-format.md#time)), so a stream that drops during the stall resumes
from before it.

**The handover order is load-bearing.** Closing the old stream before the new one is live
opens a window in which a publish reaches neither. Catch-up would repair that, but only by
refreshing; the handover avoids the refresh.

When the old stream didn't cover the rest of the page, the new one resumes from further
back ([client.md](client.md#reconnecting), "since").

Revocation is in [security.md](security.md#trust-model).

**Why:** [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md), [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md)

## Limits on the connect path

- At most **200 refs per connection** (`MAX_REFS`, a module constant), which bounds the
  work a connect does. Duplicate refs count once.
- **The URL stays under 6,000 bytes.** The client stops adding refs, in DOM order, before
  the encoded URL would exceed it ([client.md](client.md#subscribing), "refs"), so it fits the
  default request-line limits of nginx and Apache (8 KB). With integer keys the ref cap
  binds first; with UUID keys the budget does, at about 100 refs. A refused URL would
  never reach Django, so only the client can enforce this.
- **Over either limit, refuse loudly.** Over the cap, the stream subscribes to the first
  200, sends `event: warning` with the number dropped, and logs a warning on the server;
  the client logs it with `console.error`. Over the budget, the client logs the refs it
  left out with `console.error` and sends their number as `dropped=<n>`; the stream view
  validates it as a non-negative integer, ignores it otherwise, and includes it in the
  same server warning. A silently partial subscription would leave a fragment that
  renders and never updates. A page with this many live fragments should make the list
  one fragment, not each row ([recipes.md](recipes.md#live-lists), pattern A).

**Why:** [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md), [the client keeps the stream URL short](../decisions/2026-11-07-the-client-keeps-the-stream-url-short.md)
