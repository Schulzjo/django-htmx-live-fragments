# Acceptance criteria

A release is **production-ready** when every criterion below has evidence, a passing CI
job or a recorded measurement, linked from a row of `docs/readiness.md` (target, measured
result, link), which is created with the first release candidate. No evidence means not
met.

**A target is set before it is measured:** one chosen after the measurement proves
nothing. Every number below was written before the first measurement and stands as written;
changing one needs a decision file that says whether it was measured already.

Production-ready is not 1.0. These gates make a 0.x release safe to deploy; 1.0 also
needs the [field trial](#field-trial)'s evidence from two deployments.

## Conformance

Every spec rule has a test marked with the section it proves, and the CI check passes
([index.md](index.md#conformance)).

## The freshness invariant

The package makes one promise; most criteria below are ways of breaking it:

> After any sequence of writes and faults, once the system is healthy again and a page is
> visible, every fragment on it shows the current state within **T = 15 s**.

Every bound counts from the later of the two. A browser slows the timers of a hidden tab
and may freeze or discard it, so nothing is promised while a page is hidden; shown again,
it converges like any other page, and a discarded tab reloads.

Six kinds of fragment converge later than T after the system recovers:

| During the fault | Bound | How it converges |
|---|---|---|
| its refresh failed | 60 s + T | at its next retry, at most 60 s after recovery ([client.md](client.md#results), "failure") |
| its page's stream was refused (a proxy's 502 during a deploy, the stream view's 503 while the bus stalls) | 60 s + T, plus the listener's connect | the reopen comes at most 60 s after the last refusal, which comes at most `CONNECT_TIMEOUT` after the worker's listener is back ([backends.md](backends.md#the-two-backends), "reconnects"), and its catch-up refreshes what the page missed ([client.md](client.md#reconnecting), "refused stream") |
| its ref raised at connect, because a stream connected while the database was down, and a refresh of it failed | 70 s + T | the same retries bring it current; a handover at most 10 s after the first one succeeds subscribes it again, and catches up a publish in between ([client.md](client.md#unsubscribed-refs), "failed refs") |
| its ref raised at connect, and no refresh of it failed: the database returned between the connect and the client's fetch | 5 min + T | the fetch swaps it in current, but nothing shortcuts the connect backoff: the handover that subscribes it comes when the backoff runs out ([client.md](client.md#unsubscribed-refs), "failed refs") |
| the stream skipped its ref, and `allowed()` turned true before the client fetched it | 10 s + T the first time, growing to 5 min + T while skipped refs keep coming back on consecutive streams | it swaps in current; a handover subscribes it, and catches up a publish in between. The handover's delay is at most 10 s on the first such stream and doubles on each consecutive one ([client.md](client.md#unsubscribed-refs), "skipped refs") |
| its page's stream died without the browser seeing it close (a lost network path, a NAT that forgot the connection), or its connect was never answered | 2 × `HEARTBEAT_SECONDS` + T (50 s + T) | the client replaces a stream on which nothing arrived, or a connect that didn't open, for 2 × `HEARTBEAT_SECONDS`, and the new stream's catch-up refreshes what the page missed ([client.md](client.md#reconnecting), "silent stream") |

**Three exceptions.** Two are ended by the topic's next publish:

- a publish that never reached the bus because only the *publisher* was cut off
  ([publishing.md](publishing.md#refreshtopic-str-using-str--none--none---none)), or that a full bus refused under `noeviction`
  ([backends.md](backends.md#what-the-bus-and-the-database-must-provide)). Tests of this
  case assert the `ERROR` line, not convergence;
- a fragment htmx swapped in from a cached response that was rendered shortly before a
  publish ([client.md](client.md#refreshing), "a swap in flight", gives the window). An
  older cached render is refreshed.

The third is ended by a reload of a page within the limits:

- a fragment whose ref its page's stream doesn't subscribe because the page is over a
  limit: dropped over `MAX_REFS`, or left out to fit the URL budget. No publish
  refreshes it, and both sides report it
  ([stream.md](stream.md#limits-on-the-connect-path)).

**The oracle** is verify mode ([client.md](client.md#verify-mode)), and every fragment
in the test project defines `version()` (such as `max(updated_at)` and a row count). In
CI the harness also compares each fragment's `data-lf-version` with one computed from the
database, which catches a fresh render that is itself wrong; it leaves out the fragments
under the third exception, as verify mode does. The oracle runs after every
fault-injection scenario, and continuously during the soak and the field trial. The
randomised test, which has no browser, checks its own two properties instead
([below](#randomised-state-testing)).

**Why:** [verify mode](../decisions/2026-11-07-verify-mode.md)

## Fault injection

Against **both** Redis and Valkey, with **at least two** uvicorn workers and Toxiproxy
between the workers and the bus. Every row must converge under the oracle. A
[required test](#required-tests) marked *fault-injected* runs in this setup too.

| Fault | Spec | Also must hold |
|---|---|---|
| Kill the bus server mid-stream, restart it | [backends.md](backends.md#the-two-backends) | every connection gets `refresh-all` after the listener reconnects |
| Stall the bus connection for 60 s, longer than the bus clients' default `socket_timeout` and the listener's `LIVENESS_INTERVAL` | [backends.md](backends.md#the-two-backends) | during the stall the stream's heartbeats continue and their ids stop advancing ([wire-format.md](wire-format.md#time)), and once the listener has reconnected every stream gets `refresh-all` ([stream.md](stream.md#the-stream-view)) |
| Database unavailable for 2 minutes while publishes arrive; the bus stays up | [client.md](client.md#results) | the refresh view answers 500 throughout; every fragment that failed converges within 60 s + T of the database's return, without a publish |
| Database unavailable for 2 minutes while streams connect (a rotation or an injected fragment during the outage); publishes after it returns | [client.md](client.md#unsubscribed-refs) | every raising ref whose refresh failed is subscribed again within 70 s of the database's return, without waiting out the connect backoff; every publish after the return converges within its fragment's bound ([above](#the-freshness-invariant)) |
| Bus unreachable for everyone during `refresh()` | [publishing.md](publishing.md#refreshtopic-str-using-str--none--none---none) | the request returns 2xx; one `ERROR` log line per failed publish; pages converge through the listeners' refresh-all |
| Bus connection stalled (accepts, never answers) during `refresh()` | [backends.md](backends.md#pubsubbackend-and-its-client-libraries) | the request returns 2xx within `PUBLISH_TIMEOUT` per topic; one `ERROR` log line per failed publish |
| Bus connection stalled while a stream connects | [stream.md](stream.md#the-stream-view) | the stream answers 503 within `CONNECT_TIMEOUT`; the client reopens with its backoff and converges within the refused stream's bound ([above](#the-freshness-invariant)) once the bus answers |
| Bus unreachable for the publisher only | [publishing.md](publishing.md#refreshtopic-str-using-str--none--none---none), the [invariant's first exception](#the-freshness-invariant) | the request returns 2xx; one `ERROR` log line; no convergence is asserted |
| Publisher's clock 1.5 s behind the web worker's, a publish between render and connect | [wire-format.md](wire-format.md#time) | caught up anyway (inside `CATCH_UP_MARGIN`) |
| A drop, then a reconnect with `Last-Event-ID` | [stream.md](stream.md#stream-lifecycle) | the refs published since the last event before the drop are refreshed, and of the others only those published in the window [stream.md](stream.md#stream-lifecycle) derives before that event; a run that asserts no others publishes nothing in that window |
| SIGTERM one worker with 1,000 tabs connected | [stream.md](stream.md#stream-lifecycle) | reconnects spread over the `retry:` range rather than a single spike |
| A client too slow to drain its queue | [backends.md](backends.md#interface) | the queue overflows into one `refresh-all` |
| Planned rotation during a publish burst | [stream.md](stream.md#stream-lifecycle) | no refresh-all is sent |

## Randomised state testing

A Hypothesis stateful test interleaves connect, publish (committed and rolled back),
rotate, inject a fragment, remove a fragment, drop the connection, and restart the
listener; `MemoryBackend` has none, so there every open subscription receives
`REFRESH_ALL` instead. After every step it checks:

- every ref still subscribed eventually receives a refresh for every committed publish to
  its topics;
- no publish from a rolled-back transaction reaches anyone.

It runs server-side with the memory backend in every CI run, and with a fixed seed
budget against Redis nightly.

## Security

Every row of the attack table in [security.md](security.md#attacks-and-expected-results) is a
test, and the threat model has been reviewed.

## Capacity and endurance

All thresholds are measured on one reference machine described next to the
numbers. A latency runs from the commit of the write to the end of the swap in the
viewer's page; CPU is a share of one core. A database pool is exhausted when a request
fails for want of a connection; one that waits for a connection is counted in its latency.

| Scenario | Target |
|---|---|
| Alice→Bob latency, two processes, Redis backend | p50 < 300 ms, p99 < 500 ms (the client's 0–250 ms jitter alone averages 125 ms) |
| 1,000 idle streams on one worker | memory < 100 KB per stream, its idle thread included; one thread per stream and no more ([backends.md](backends.md#what-a-backend-does)); CPU at rest < 5%; exactly **one** subscription connection per process, and command connections that don't grow with the number of streams (`CLIENT LIST`); no database connection held |
| Bus outage with 1,000 tabs on four workers: stop the bus for 30 s, restart it | every tab converges within the [invariant's bounds](#the-freshness-invariant); the `refresh-all` wave lasts at least 4 s; database pool never exhausted |
| Fan-out: one shared topic, 500 viewers, one write per second, 60 s | latency p99 < 1 s; database pool never exhausted; no errors |
| Rolling restart of one of four workers, 1,000 tabs | every tab converges within the [invariant's bounds](#the-freshness-invariant); the reconnect wave lasts at least 5 s (the jitter works) |
| Steady cost of rotation at 1,000 tabs, on pages with no publish | < 1 extra render per second (the handover sends no refresh-all) |
| Soak: 24 h at 200 tabs and 5 writes per second | no growth in file descriptors or memory after warm-up; zero oracle failures |
| 500 new topics subscribed at once on one worker, the bus 20 ms away | every subscribe and its reads inside `CONNECT_TIMEOUT` |
| 50 concurrent streams from one session | recorded, not gated ([security.md](security.md#a-limit-on-concurrent-streams)) |
| Behind nginx or Caddy with HTTP/2, 10 tabs in one browser | every tab stays live (the 6th tab doesn't stall) |

**Why:** [the idle-stream memory target is 100 KB](../decisions/2026-12-20-the-idle-stream-memory-target.md)

## Compatibility

- **CI runs three tiers, each over its own axes**, not one cross-product:
  - the server tests on Python 3.12–3.15 × Django 5.2 LTS, 6.0, 6.1, on
    SQLite, and once more on PostgreSQL. Python 3.15 is
    non-blocking until Django declares support for it;
  - the browser tests in Chromium, Firefox and WebKit × the oldest supported htmx ([index.md](index.md#what-the-user-writes)) and the newest 2.x.
    EventSource reconnection and `pagehide` differ between engines;
  - the bus tests against Redis 7, Redis 8 and Valkey 8, under both client libraries.
- **Deployment docs verified by deploying from them:** nginx and Caddy with HTTP/2 in
  front of uvicorn, each passing the 10-tabs-in-one-browser test.

## Packaging and documentation

- The wheel installed from TestPyPI into a fresh Django project contains the JS asset and
  `py.typed`, and passes the README quick start unchanged.
- The licences of both client libraries (`valkey`, `redis`), at the versions the extras
  allow, are confirmed MIT.
- **The fresh-reader test:** someone new to the project goes from `pip install` to a live
  fragment in their own app using only the README, in under 30 minutes.
- Every setting, check, event name and URL in this spec appears in the reference docs.

## Field trial

Only deployments whose results the maintainer can see count: their own, or ones whose
operators report them (a pinned GitHub discussion collects the reports).

- **Production-ready:** at least one deployment runs in production with verify mode on
  for **4 weeks** and at least **10,000** checks, with **zero**
  stale fragments traced to the package. A check counts once the refresh view has answered
  it with the fragment, as [the recipe](recipes.md#watching-verify-mode-in-production)
  counts them, also when the client then discards it. A report traced to a write that doesn't call
  `refresh()` doesn't count against it. One traced to the package becomes a
  fault-injection scenario, and the trial restarts.
- **1.0:** the same evidence from two deployments, at least one not run by the
  maintainer.

## Required tests

Named tests that pin a failure mode no ordinary test catches, each marked with the section
it proves. Browser tests run in CI (Playwright).

| Test | Pins | Spec |
|---|---|---|
| **on-commit:** every publish test uses `django_capture_on_commit_callbacks`, and one `transaction=True` test asserts that a rollback publishes nothing | pytest-django's default `django_db` never commits, so a naive test passes for the wrong reason | [publishing.md](publishing.md#refreshtopic-str-using-str--none--none---none) |
| **robust publish:** a backend that raises inside `on_commit` doesn't fail the request and logs at `ERROR` on `django_live_fragments`, naming the topic | a publish raising after commit turns a successful write into a 500 | [publishing.md](publishing.md#refreshtopic-str-using-str--none--none---none) |
| **idle subscription:** a subscription idle for 30 s still delivers, and its listener hasn't reconnected (no `refresh-all`), against real Redis **and** Valkey, with both client libraries | a client's default `socket_timeout` ending a quiet subscription | [backends.md](backends.md#pubsubbackend-and-its-client-libraries) |
| **dead subscription** (fault-injected): stop the listener; the stream's response ends, and the next connect to that worker opens a stream with a new listener. Separately, drop the listener's bus connection; once it reconnects, every open stream gets `refresh-all` | a dead bus subscription behind a healthy-looking stream | [stream.md](stream.md#the-stream-view) |
| **quiet page** (browser): a page with no publish for longer than `LAST_PUBLISHED_TTL` rotates without `refresh-all` | the client can only resume from ids it can read | [client.md](client.md#reconnecting) |
| **stalled listener** (fault-injected): stall one worker's bus connection; its streams' ids stop advancing, and a stream that drops during the stall catches up on what it missed after reconnecting to another worker | heartbeats that claim freshness the stream doesn't have | [wire-format.md](wire-format.md#time) |
| **bus gap** (fault-injected): a stream that ended during a bus outage reconnects, on another worker, after the bus is back; it gets `refresh-all` | publishes lost in the outage recorded no time, so catch-up finds nothing | [stream.md](stream.md#stream-lifecycle) |
| **fresh bus** (fault-injected): stop every worker, publish from a separate process, restart the bus without its data, start the workers; a stream that reconnects with its old `Last-Event-ID` gets `refresh-all`. Restarting only the workers, with the bus's data intact, sends none | a bus that lost its times while no listener was connected to notice, so catch-up finds nothing | [stream.md](stream.md#stream-lifecycle) |
| **slow publish** (fault-injected): a publish stamped before a stream's last id reaches the bus after the stream dropped (its send held for 1.9 s, the publisher's clock 1.5 s behind); the stream catches it up when it reconnects | a timestamp taken before a slow send, falling outside the margin | [wire-format.md](wire-format.md#time) |
| **connect burst** (fault-injected): 50 subscribes at once, each of a new topic, with the bus 200 ms away, all succeed | one new subscription per round trip to the bus | [backends.md](backends.md#the-two-backends) |
| **refused stream** (browser): the stream answers 502 once; the client reopens it and the page converges | EventSource never retries after a non-200 response | [client.md](client.md#reconnecting) |
| **back/forward cache** (browser, Chromium only): leave a page, publish, come back, and first assert that the page came from the bfcache (`pageshow` with `persisted` true); the page converges with exactly one stream, also when a reopen was pending as it left. It runs in Chromium launched as `channel="chromium"` without `--disable-back-forward-cache`: Playwright's default Chromium, Firefox and WebKit never restore a page from the bfcache, so going back reloads it and the test would pass for the wrong reason | a restored page has no stream and no DOM change to announce it; a frozen timer fires on return | [client.md](client.md#reconnecting) |
| **refused rotation** (browser): the new stream of a rotation answers 502; the page ends with one stream and converges | the old stream's native retry and the client's reopen racing | [client.md](client.md#reconnecting) |
| **skipped ref** (browser): an object deleted between render and connect, and a fragment whose user loses access before a rotation with no publish in between, are both removed from the page; a forged ref's fetch gets 403 | a fragment that renders and is never refreshed again, showing deleted or revoked data | [stream.md](stream.md#the-stream-view) |
| **skipped ref comes back** (browser): a ref skipped at connect whose `allowed()` is true by the time of its fetch swaps in, gets a handover that starts within 10 s (the first such stream), and shows a publish made in between; a fragment whose `allowed()` is false for the stream and true for the refresh view reconnects at growing intervals up to 5 minutes, never in a loop | a fragment back on the page with nothing subscribed to it | [client.md](client.md#unsubscribed-refs) |
| **raising ref** (browser): a fragment's `allowed()` raises once at connect; the other refs stay live throughout, and the raising one is live within T | a passing error that leaves a fragment deaf until the next rotation | [stream.md](stream.md#the-stream-view) |
| **held id** (browser): a publish to the raising ref's topic, after a live `refresh` for another ref and before the retry, still reaches it | an id that claims publishes the stream never delivered | [wire-format.md](wire-format.md#time) |
| **always-raising ref** (browser): a fragment that always raises is logged with `console.error`, retried at growing intervals up to 5 minutes, and never causes `refresh-all` | a broken fragment that makes every tab reconnect every few seconds | [client.md](client.md#unsubscribed-refs) |
| **recovered ref** (browser): after a database outage during which the stream connected, a handover that subscribes the raising refs again starts within 10 s of their first successful refresh | a recovered fragment left unsubscribed for minutes | [client.md](client.md#unsubscribed-refs) |
| **nested result** (browser): a container's refresh is in flight when a nested fragment's refresh returns 403; only the nested fragment is removed. A container's refresh is in flight when a nested fragment's refresh returns 200 and is swapped, and the container's then returns 500; the container is marked `data-lf-stale` and retried | `htmx:afterRequest` bubbles from nested requests, and fires again on the container after a nested swap | [client.md](client.md#refreshing) |
| **swap in flight** (browser, fault-injected): a card's edit commits after a container's refresh has read the card and before its swap lands; the card ends current. The same for a fragment re-rendered by an `hx-boost` navigation to a page with the same fragments, and by an app `hx-get`. A publish that arrived before the request was sent causes no extra refresh. A boosted navigation answered from a cache, with a render older than the stream's last `id`, ends current | a swap that replaces a fragment with an older render while the ref set stays the same, so nothing catches it up | [client.md](client.md#refreshing) |
| **history restore** (browser): under `hx-boost`, leave a page for one that shows the same fragments, publish, and go back; the restored fragment ends current, from htmx's cache and with the cache disabled, and on the newest htmx also with `htmx.config.globalViewTransitions = true`, and when the handover's stream answers 502 once. A fragment restored with `data-lf-stale` is refreshed | a restored snapshot that looks as new as the stream's last `id`, so catch-up skips what was published since it rendered | [client.md](client.md#reconnecting) |
| **cross-process:** a publish from a separate OS process (a management command in a subprocess) reaches a stream | publishing must work outside the web process, with no registry loaded | [backends.md](backends.md#what-a-backend-does) |
| **one subscription:** 200 concurrent streams use **one** subscription connection per process; a connect whose client leaves while middleware's response phase runs leaves no subscription behind | one bus connection per tab exhausts file descriptors | [backends.md](backends.md#what-a-backend-does) |
| **two consecutive updates** to the same fragment both land (browser) | a response without the wrapper works exactly once | [fragments.md](fragments.md#one-render-path) |
| **inheritance, page to wrapper** (browser): on a page whose `<body>` sets `hx-target`, `hx-select`, `hx-confirm` and `hx-push-url`, a refresh swaps the wrapper in place with no dialog and no history entry | a page-level htmx attribute redirecting or blocking every refresh | [fragments.md](fragments.md#one-render-path) |
| **inheritance, wrapper to content** (browser): an `hx-post` button inside the fragment swaps its own `innerHTML`, and a refresh arriving while its request is in flight doesn't abort it; the same button with its own `hx-target`, or inside an element that sets one, swaps that target | the wrapper's own attributes leaking into the fragment's content | [recipes.md](recipes.md#htmx-inside-a-fragment) |
| **inheritance, page to boosted link** (browser): on a page whose `<body>` sets `hx-boost` and `hx-target`, a plain link and a plain form inside a fragment, or inside one nested in it, swap the page's target, as they do outside | a link in a fragment replacing the whole `<body>`, navigation included | [client.md](client.md#boosted-links-and-forms) |
| **request start:** `data-lf-at` is the time the request started, not the time of the render: a view that sleeps before rendering yields the earlier time, through the ASGI handler and both test clients, and with no middleware installed | a slow view opening a gap between its reads and `since` that catch-up never covers | [fragments.md](fragments.md#one-render-path) |
| **atomic requests:** with `ATOMIC_REQUESTS = True` on every database, the stream connects and delivers, and holds no transaction | Django raises `RuntimeError` for an async view under `ATOMIC_REQUESTS`, so every stream answers 500 | [stream.md](stream.md#the-stream-view) |
| **gzip:** with `GZipMiddleware` installed, the stream's first frame and a live `refresh` arrive as they are written, uncompressed, on every supported Django version | Django 6.0 compresses a streaming body without flushing, so a stream opens and nothing arrives, with no error | [stream.md](stream.md#the-stream-view) |
| **no held connection:** with database sessions and `SESSION_SAVE_EVERY_REQUEST = True`, a logged-in user's open stream holds no database connection | response middleware opening a connection after the view closed its own, kept until the stream ends: one per open tab | [stream.md](stream.md#the-stream-view) |
| **wrapper tag** (browser): a fragment with `tag = "tr"` renders as a row of its table, takes two consecutive updates in place, is removed when gone, and passes a verify-mode check; `tag = "Not A Tag"` raises when the class is defined | a `<div>` wrapper the browser moves out of its table, with a 200 on every response | [fragments.md](fragments.md#livefragment) |
| **WSGI:** the stream view reached through the WSGI handler raises `ImproperlyConfigured`, naming the requirement | a stream under `runserver` that never sends a byte, behind a page that renders | [stream.md](stream.md#the-stream-view) |
| **first paint equals refresh output:** for a fragment whose template uses `{% csrf_token %}`, the tag's render and the refresh view's response are equal except for `data-lf-at` and the masked CSRF token | the two callers of the render path drift apart | [fragments.md](fragments.md#one-render-path) |
| **keyed IDOR:** a refresh URL with another user's key gets 403, using the recommended lookup, and the stream skips that ref with no `ERROR` line | a keyed fragment whose `allowed()` ignores the key | [security.md](security.md#attacks-and-expected-results) |
| **key type:** for a fragment with `key_type = int`, the keys `abc`, `007` and `1_000` get 404 from the refresh view and are skipped by the stream with no `ERROR` line, and the tag raises for them; the same for `uuid.UUID` with an upper-case UUID, and for either with the key left out | a forged or missing key that makes the fragment's own code raise, giving anyone a 500 and an `ERROR` line on demand | [wire-format.md](wire-format.md#refs-and-keys) |
| **wrong override:** an `async def allowed()` raises when the fragment is defined; one that returns a coroutine, an uncalled method or `None` shows nothing through the tag, the refresh view or the stream | a truthy value that isn't `True`, which lets everyone in | [fragments.md](fragments.md#livefragment) |
| **restless page** (browser): on a page whose text changes every 20 ms, an inserted fragment is subscribed and a publish to it lands, and a removed one is unsubscribed | a debounce that restarts for ever | [client.md](client.md#subscribing) |
| **stream in a test case:** after a stream connect inside a `TestCase`, the test's next query succeeds | closing the connection that holds the caller's transaction, which an in-memory SQLite database ignores | [stream.md](stream.md#the-stream-view) |
| **re-registration:** the same class registered again under a reload doesn't raise | module reloads and double imports | [fragments.md](fragments.md#livefragment) |
| **two users** (browser): Alice posts, Bob's page updates without Bob acting; Bob doesn't receive Alice's private fragment | the whole loop, end to end | [index.md](index.md#the-loop) |
| **burst** (browser, fault-injected): 20 publishes in 100 ms with refresh latency held above 200 ms; the fragment ends on the last state | htmx's `queue:last` drops the trailing refresh after an `outerHTML` swap | [client.md](client.md#refreshing) |
| **handover** (browser, fault-injected): publish while the client swaps streams after an injected fragment; both the old and the new fragments end current | reopening a stream leaves a window in which publishes are lost | [stream.md](stream.md#stream-lifecycle) |
| **handover from a stream that can't vouch** (browser, fault-injected): the fragment is injected while the old stream is down (retrying, or waiting to reopen), while it holds its id for a ref that raised, and while it is open on a worker whose bus connection is stalled; a publish to an old ref, or to the raising ref after its fetch, made before the injected fragment rendered, still lands | a handover that resumes from the new elements skips what the old stream never delivered | [client.md](client.md#reconnecting) |
| **silent stream** (browser, fault-injected): the stream's connection stops delivering without closing; the client opens a new stream within 2 × `HEARTBEAT_SECONDS`, and a publish made while it was silent lands. A connect that is accepted and never answered, whether the client opened it or EventSource retried a dropped stream, is replaced within 2 × `HEARTBEAT_SECONDS`, and the page converges | an open connection on which nothing arrives counts as healthy, and the page stays stale with nothing to show it | [client.md](client.md#reconnecting) |
| **over limit:** `MAX_REFS` + 1 refs produce `event: warning` and a server log line | a capped subscription renders fine and never updates | [stream.md](stream.md#limits-on-the-connect-path) |
| **URL budget** (browser, behind nginx with its default buffers): a page of 200 fragments with UUID keys opens a stream within `URL_BUDGET`, logs the refs left out with `console.error`, and the server logs a warning with their number | a URL a proxy refuses before Django sees it, retried forever, with no fragment live | [stream.md](stream.md#limits-on-the-connect-path) |
| **catch-up:** with nothing published in the `CATCH_UP_MARGIN` before the page's request, a publish between render and connect refreshes exactly that fragment, and a page with no publish since then issues **zero** refreshes on connect; a `since` older than `LAST_PUBLISHED_TTL` gets `refresh-all` | refresh-everything on every connect | [stream.md](stream.md#stream-lifecycle) |
| **gone:** a deleted object removes its fragment; a cancelled `lf:gone` keeps it and drops it from the subscription; a 500 sets `data-lf-stale`; repeated 500s are retried at growing intervals up to 60 s, and the first 200 swaps in and clears the mark; a refresh whose request an app cancels in `htmx:beforeRequest`, or aborts with `htmx:abort`, is marked `data-lf-stale` after 30 s, and the next publish still refreshes the fragment | showing deleted or revoked data, or a fragment left stale after its view recovers, or held in flight for good | [client.md](client.md#results) |
| **foreign response** (browser): a refresh answered by a proxy with an unmarked 403, 404 and 200 (a login page), and by a middleware in front of the view with 401 and 429, both unmarked and marked, keeps the fragment in place with its content, marks it `data-lf-stale`, and never swaps the login page in. With `htmx.config.responseHandling` set to swap 4xx and 5xx, a marked 403 still fires a cancellable `lf:gone` with the content in place, and a 500's body is not swapped in | a status from something other than the refresh view, deleting live content or swapping a login page into the fragment | [fragments.md](fragments.md#the-refresh-view) |
| **verify** (browser): a write with no `refresh()` is reported within the bound in [client.md](client.md#verify-mode) on a page with n refs to check, for n = 1 and n = 5; a publish in transit, a stream that drops during the wait, a bus outage that outlasts the wait, a refresh of the ref that fails during the wait, a 403 on the check, a ref left out of the URL, a ref dropped over the ref cap and a ref named in `failed_refs` or `skipped_refs` report nothing | an oracle that cries wolf, or never fires | [client.md](client.md#verify-mode) |
| **navigation** (browser): click five links; no reload loop, no console errors | EventSource reports navigating away like a refused stream | [client.md](client.md#reconnecting) |
| **one EventSource** (browser): the page opens exactly one stream | per-fragment streams exhaust the browser's connection pool | [client.md](client.md#subscribing) |
| **script runs under uvicorn** (browser): the page is served by uvicorn and the client script ran | static files 404 under uvicorn and no server test notices | [index.md](index.md#what-the-user-writes) |
| **htmx event order** (browser): every fact the client relies on | the client is built on browser behaviour no server test sees | [client.md](client.md#the-htmx-event-order-this-relies-on) |
| **live lists** (browser): both patterns, including add, delete and move between boards | new items that nothing subscribes to | [recipes.md](recipes.md#live-lists) |
| **widgets** (browser): option B keeps its echarts instance and zoom across three refreshes; `hx-preserve` survives the wrapper's swap; option A keeps at most one live instance per element over 20 refreshes; a gone fragment disposes its chart | lost widget state and leaked instances | [recipes.md](recipes.md#client-side-widgets) |
| **template comments:** no template in the package contains a multi-line `{# … #}` or an unclosed `{% comment %}` | both render as text, with a 200, on every page | none: it proves a repository convention ([AGENTS.md](../../AGENTS.md#conventions)), not a spec rule, and carries no spec marker |
| **unpublished write:** in the test project, `QuerySet.update()` refreshes nothing | the honest limit stays true and visible | [index.md](index.md#the-package-in-one-paragraph) |
| **no subscriber:** in `DEBUG`, the memory backend logs a publish that reached no subscriber | a topic nobody lists succeeds silently | [backends.md](backends.md#the-two-backends) |
| **stream rotation cost:** the rotation target in [capacity](#capacity-and-endurance) holds at 1,000 tabs | a handover that falls back to refresh-all | [stream.md](stream.md#stream-lifecycle) |
