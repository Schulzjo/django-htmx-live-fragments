# Acceptance criteria

A release is **production-ready** when every criterion below has evidence, a passing CI
job or a recorded measurement, linked from a row of `docs/readiness.md` (target, measured
result, link), which is created with the first release candidate. No evidence means not
met.

**Numbers marked *(proposed)* are placeholders** until the maintainer sets them, before
any capacity measurement: a target chosen after the measurement proves nothing.

Production-ready is not 1.0. These gates make a 0.x release safe to deploy; 1.0 also
needs the [field trial](#field-trial)'s evidence from two deployments.

## Conformance

Every spec rule has a test marked with the section it proves, and the CI check passes
([index.md](index.md#conformance)).

## The freshness invariant

The package makes one promise; most criteria below are ways of breaking it:

> After any sequence of writes and faults, once the system is healthy again, every fragment
> on every open page shows the current state within **T = 15 s** *(proposed)*.

Three kinds of fragment converge later than T after the system recovers:

| During the fault | Bound | How it converges |
|---|---|---|
| its refresh failed | 60 s + T | at its next retry, at most 60 s after recovery ([client.md](client.md#results), "failure") |
| its ref raised at connect, because a stream connected while the database was down | 70 s + T | the same retries bring it current; a handover at most 10 s after the first one succeeds subscribes it again, and catches up a publish in between ([client.md](client.md#unsubscribed-refs), "failed refs") |
| the stream skipped its ref, and `allowed()` turned true before the client fetched it | 10 s + T | it swaps in current; a handover at most 10 s later subscribes it, and catches up a publish in between ([client.md](client.md#unsubscribed-refs), "skipped refs") |

**The one exception:** a publish that never reached the bus because only the
*publisher* was cut off ([publishing.md](publishing.md)). The invariant holds again from
that topic's next publish; tests of this case assert the `ERROR` line, not convergence.

**The oracle** is verify mode ([client.md](client.md#verify-mode)), and every fragment
in the test project defines `version()` (such as `max(updated_at)` and a row count). In
CI the harness also compares each fragment's `data-lf-version` with one computed from the
database, which catches a fresh render that is itself wrong. The oracle runs after every
fault-injection and randomised scenario, and continuously during the soak and the field
trial.

**Why:** [verify mode](../decisions/2026-11-07-verify-mode.md)

## Fault injection

Against **both** Redis and Valkey, with **at least two** uvicorn workers and Toxiproxy
between the workers and the bus. Every row must converge under the oracle. A
[required test](#required-tests) marked *fault-injected* runs in this setup too.

| Fault | Spec | Also must hold |
|---|---|---|
| Kill the bus server mid-stream, restart it | [backends.md](backends.md) | every connection gets `refresh-all` after the listener reconnects |
| Stall the bus connection longer than any client default timeout (60 s) | [backends.md](backends.md) | the stream never keeps sending heartbeats over a dead subscription |
| Database unavailable for 2 minutes while publishes arrive; the bus stays up | [client.md](client.md#results) | the refresh view answers 500 throughout; every fragment that failed converges within 60 s + T of the database's return, without a publish |
| Database unavailable for 2 minutes while streams connect (a rotation or an injected fragment during the outage); publishes after it returns | [client.md](client.md#unsubscribed-refs) | every raising ref is subscribed again within 70 s of the database's return, without waiting out the connect backoff; every publish after the return converges within 70 s + T |
| Bus unreachable for everyone during `refresh()` | [publishing.md](publishing.md) | the request returns 2xx; one `ERROR` log line per failed publish; pages converge through the listeners' refresh-all |
| Bus connection stalled (accepts, never answers) during `refresh()` | [backends.md](backends.md#pubsubbackend-and-its-client-libraries) | the request returns 2xx within `PUBLISH_TIMEOUT` per publish; one `ERROR` log line per failed publish |
| Bus connection stalled while a stream connects | [stream.md](stream.md#the-stream-view) | the stream answers 503 within 5 s; the client reopens with its backoff and converges once the bus answers |
| Bus unreachable for the publisher only | [publishing.md](publishing.md), the invariant's exception | the request returns 2xx; one `ERROR` log line; no convergence is asserted |
| Publisher's clock 1.5 s behind the web worker's, a publish between render and connect | [wire-format.md](wire-format.md#time) | caught up anyway (inside `CATCH_UP_MARGIN`) |
| A drop, then a reconnect with `Last-Event-ID` | [stream.md](stream.md#stream-lifecycle) | only the refs published while disconnected are refreshed |
| SIGTERM one worker with 1,000 tabs connected | [stream.md](stream.md#stream-lifecycle) | reconnects spread over the `retry:` range rather than a single spike |
| A client too slow to drain its queue | [backends.md](backends.md#interface) | the queue overflows into one `refresh-all` |
| Planned rotation during a publish burst | [stream.md](stream.md#stream-lifecycle) | no refresh-all is sent |

## Randomised state testing

A Hypothesis stateful test interleaves connect, publish (committed and rolled back),
rotate, inject a fragment, remove a fragment, drop the connection, and restart the
listener. After every step it checks:

- every ref still subscribed eventually receives a refresh for every committed publish to
  its topics;
- no publish from a rolled-back transaction reaches anyone.

It runs server-side with the memory backend in every CI run, and with a fixed seed
budget against Redis nightly.

## Security

Every row of the attack table in [security.md](security.md#attacks-and-expected-results) is a
test, and the threat model has been reviewed.

## Capacity and endurance

All thresholds *(proposed)*, measured on one reference machine described next to the
numbers.

| Scenario | Target |
|---|---|
| Alice→Bob latency, two processes, Redis backend | p50 < 300 ms, p99 < 500 ms (the client's 0–250 ms jitter alone averages 125 ms) |
| 1,000 idle streams on one worker | memory < 50 KB per stream; CPU at rest < 5%; exactly **one** bus connection per process (`CLIENT LIST`); no database connection held |
| Bus outage with 1,000 tabs on four workers: stop the bus for 30 s, restart it | every tab converges within T; the `refresh-all` wave lasts at least 4 s; database pool never exhausted |
| Fan-out: one shared topic, 500 viewers, one write per second, 60 s | refresh p99 < 1 s; database pool never exhausted; no errors |
| Rolling restart of one of four workers, 1,000 tabs | every tab converges within T; the reconnect wave lasts at least 5 s (the jitter works) |
| Steady cost of rotation at 1,000 tabs | < 1 extra render per second (the handover sends no refresh-all) |
| Soak: 24 h at 200 tabs and 5 writes per second | no growth in file descriptors or memory after warm-up; zero oracle failures |
| 50 concurrent streams from one session | recorded, not gated ([security.md](security.md#a-limit-on-concurrent-streams)) |
| Behind nginx or Caddy with HTTP/2, 10 tabs in one browser | every tab stays live (the 7th tab doesn't stall) |

## Compatibility

- **CI runs three tiers, each over its own axes**, not one cross-product:
  - the server tests on Python 3.12–3.15 × Django 5.2 LTS, 6.0, 6.1. Python 3.15 is
    non-blocking until Django declares support for it;
  - the browser tests in Chromium, Firefox and WebKit × the oldest and newest htmx 2.x.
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
  for **4 weeks** *(proposed)* and at least **10,000** checks *(proposed)*, with **zero**
  stale fragments traced to the package. A report traced to a write that doesn't call
  `refresh()` doesn't count against it. One traced to the package becomes a
  fault-injection scenario, and the trial restarts.
- **1.0:** the same evidence from two deployments, at least one not run by the
  maintainer.

## Required tests

Named tests that pin a failure mode no ordinary test catches, each marked with the section
it proves. Browser tests run in CI (Playwright).

| Test | Pins | Spec |
|---|---|---|
| **on-commit:** every publish test uses `django_capture_on_commit_callbacks`, and one `transaction=True` test asserts that a rollback publishes nothing | pytest-django's default `django_db` never commits, so a naive test passes for the wrong reason | [publishing.md](publishing.md) |
| **robust publish:** a backend that raises inside `on_commit` doesn't fail the request and logs at `ERROR` on `django_live_fragments`, naming the topic | a publish raising after commit turns a successful write into a 500 | [publishing.md](publishing.md) |
| **idle subscription:** a subscription idle for 30 s still delivers, against real Redis **and** Valkey, with both client libraries | a 5 s client `socket_timeout` silently kills idle subscriptions | [backends.md](backends.md#pubsubbackend-and-its-client-libraries) |
| **dead subscription:** stop the listener; the stream's response ends. Separately, drop the listener's bus connection; once it reconnects, every open stream gets `refresh-all` | a dead bus subscription behind a healthy-looking stream | [stream.md](stream.md#the-stream-view) |
| **quiet page** (browser): a page with no publish for longer than `LAST_PUBLISHED_TTL` rotates without `refresh-all` | the client can only resume from ids it can read | [client.md](client.md#reconnecting) |
| **stalled listener:** stall one worker's bus connection; its streams' ids stop advancing, and a stream that drops during the stall catches up on what it missed after reconnecting to another worker | heartbeats that claim freshness the stream doesn't have | [wire-format.md](wire-format.md#time) |
| **bus gap:** a stream that ended during a bus outage reconnects, on another worker, after the bus is back; it gets `refresh-all` | publishes lost in the outage recorded no time, so catch-up finds nothing | [stream.md](stream.md#stream-lifecycle) |
| **fresh bus:** stop every worker, publish from a separate process, restart the bus without its data, start the workers; a stream that reconnects with its old `Last-Event-ID` gets `refresh-all`. Restarting only the workers, with the bus's data intact, sends none | a bus that lost its times while no listener was connected to notice, so catch-up finds nothing | [stream.md](stream.md#stream-lifecycle) |
| **slow publish:** a publish stamped before a stream's last id reaches the bus after the stream dropped (its send held for 1.9 s, the publisher's clock 1.5 s behind); the stream catches it up when it reconnects | a timestamp taken before a slow send, falling outside the margin | [wire-format.md](wire-format.md#time) |
| **refused stream** (browser): the stream answers 502 once; the client reopens it and the page converges | EventSource never retries after a non-200 response | [client.md](client.md#reconnecting) |
| **back/forward cache** (browser): leave a page, publish, come back through the bfcache; the page converges with exactly one stream, also when a reopen was pending as it left | a restored page has no stream and no DOM change to announce it; a frozen timer fires on return | [client.md](client.md#reconnecting) |
| **refused rotation** (browser): the new stream of a rotation answers 502; the page ends with one stream and converges | the old stream's native retry and the client's reopen racing | [client.md](client.md#reconnecting) |
| **skipped ref** (browser): an object deleted between render and connect, and a fragment whose user loses access before a rotation with no publish in between, are both removed from the page; a forged ref's fetch gets 403 | a fragment that renders and is never refreshed again, showing deleted or revoked data | [stream.md](stream.md#the-stream-view) |
| **skipped ref comes back** (browser): a ref skipped at connect whose `allowed()` is true by the time of its fetch swaps in, is subscribed within 10 s, and shows a publish made in between; a fragment whose `allowed()` is false for the stream and true for the refresh view reconnects at growing intervals up to 5 minutes, never in a loop | a fragment back on the page with nothing subscribed to it | [client.md](client.md#unsubscribed-refs) |
| **raising ref** (browser): a fragment's `allowed()` raises once at connect; the other refs stay live throughout, and the raising one is live within T | a passing error that leaves a fragment deaf until the next rotation | [stream.md](stream.md#the-stream-view) |
| **held id** (browser): a publish to the raising ref's topic, after a live `refresh` for another ref and before the retry, still reaches it | an id that claims publishes the stream never delivered | [wire-format.md](wire-format.md#time) |
| **always-raising ref** (browser): a fragment that always raises is logged with `console.error`, retried at growing intervals up to 5 minutes, and never causes `refresh-all` | a broken fragment that makes every tab reconnect every few seconds | [client.md](client.md#unsubscribed-refs) |
| **recovered ref** (browser): after a database outage during which the stream connected, the raising refs are subscribed again within 10 s of their first successful refresh | a recovered fragment left unsubscribed for minutes | [client.md](client.md#unsubscribed-refs) |
| **nested result** (browser): a container's refresh is in flight when a nested fragment's refresh returns 403; only the nested fragment is removed | `htmx:afterRequest` bubbles from nested requests | [client.md](client.md#refreshing) |
| **swap in flight** (browser, fault-injected): a card's edit commits after a container's refresh has read the card and before its swap lands; the card ends current. The same for a fragment re-rendered by an `hx-boost` navigation to a page with the same fragments, and by an app `hx-get`. A publish that arrived before the request was sent causes no extra refresh | a swap that replaces a fragment with an older render while the ref set stays the same, so nothing catches it up | [client.md](client.md#refreshing) |
| **history restore** (browser): under `hx-boost`, leave a page for one that shows the same fragments, publish, and go back; the restored fragment ends current, from htmx's cache and with the cache disabled. A fragment restored with `data-lf-stale` is refreshed | a restored snapshot that looks as new as the stream's last `id`, so catch-up skips what was published since it rendered | [client.md](client.md#reconnecting) |
| **cross-process:** a publish from a separate OS process (a management command in a subprocess) reaches a stream | publishing must work outside the web process, with no registry loaded | [backends.md](backends.md) |
| **one connection:** 200 concurrent streams use **one** bus connection per process | one bus connection per tab exhausts file descriptors | [backends.md](backends.md#what-a-backend-does) |
| **two consecutive updates** to the same fragment both land (browser) | a response without the wrapper works exactly once | [fragments.md](fragments.md#one-render-path) |
| **inheritance, page to wrapper** (browser): on a page whose `<body>` sets `hx-target`, `hx-select`, `hx-confirm` and `hx-push-url`, a refresh swaps the wrapper in place with no dialog and no history entry | a page-level htmx attribute redirecting or blocking every refresh | [fragments.md](fragments.md#one-render-path) |
| **inheritance, wrapper to content** (browser): an `hx-post` button inside the fragment swaps its own `innerHTML`, and a refresh arriving while its request is in flight doesn't abort it; the same button with its own `hx-target`, or inside an element that sets one, swaps that target | the wrapper's own attributes leaking into the fragment's content | [recipes.md](recipes.md#htmx-inside-a-fragment) |
| **request start:** `data-lf-at` is the time the request started, not the time of the render: a view that sleeps before rendering yields the earlier time, through the ASGI handler and both test clients, and with no middleware installed | a slow view opening a gap between its reads and `since` that catch-up never covers | [fragments.md](fragments.md#one-render-path) |
| **atomic requests:** with `ATOMIC_REQUESTS = True` on every database, the stream connects and delivers, and holds no transaction | Django raises `RuntimeError` for an async view under `ATOMIC_REQUESTS`, so every stream answers 500 | [stream.md](stream.md#the-stream-view) |
| **wrapper tag** (browser): a fragment with `tag = "tr"` renders as a row of its table, takes two consecutive updates in place, is removed when gone, and passes a verify-mode check; `tag = "Not A Tag"` raises when the class is defined | a `<div>` wrapper the browser moves out of its table, with a 200 on every response | [fragments.md](fragments.md#livefragment) |
| **WSGI:** the stream view reached through the WSGI handler raises `ImproperlyConfigured`, naming the requirement | a stream under `runserver` that never sends a byte, behind a page that renders | [stream.md](stream.md#the-stream-view) |
| **first paint equals refresh output** | the two callers of the render path drift apart | [fragments.md](fragments.md#one-render-path) |
| **keyed IDOR:** a refresh URL with another user's key gets 403, using the recommended lookup; so does the same fragment's URL with the key left out, and the stream skips that ref with no `ERROR` line | a keyed fragment whose `allowed()` ignores the key | [security.md](security.md) |
| **key type:** for a fragment with `key_type = int`, the keys `abc`, `007` and `1_000` get 404 from the refresh view and are skipped by the stream with no `ERROR` line, and the tag raises for them; the same for `uuid.UUID` with an upper-case UUID | a forged key that makes the recommended lookup raise, giving anyone a 500 and an `ERROR` line on demand | [wire-format.md](wire-format.md#refs-and-keys) |
| **re-registration:** the same class registered again under a reload doesn't raise | module reloads and double imports | [fragments.md](fragments.md#livefragment) |
| **two users** (browser): Alice posts, Bob's page updates without Bob acting; Bob doesn't receive Alice's private fragment | the whole loop, end to end | [index.md](index.md#the-loop) |
| **burst** (browser, fault-injected): 20 publishes in 100 ms with refresh latency held above 200 ms; the fragment ends on the last state | htmx's `queue:last` drops the trailing refresh after an `outerHTML` swap | [client.md](client.md#refreshing) |
| **handover** (browser, fault-injected): publish while the client swaps streams after an injected fragment; both the old and the new fragments end current | reopening a stream leaves a window in which publishes are lost | [stream.md](stream.md#stream-lifecycle) |
| **handover from a stream that can't vouch** (browser): the fragment is injected while the old stream is down (retrying, or waiting to reopen), and while it holds its id for a ref that raised; a publish to an old ref, or to the raising ref after its fetch, made before the injected fragment rendered, still lands | a handover that resumes from the new elements skips what the old stream never delivered | [client.md](client.md#reconnecting) |
| **over limit:** 201 refs produce `event: warning` and a server log line | a capped subscription renders fine and never updates | [stream.md](stream.md#limits-on-the-connect-path) |
| **URL budget** (browser, behind nginx with its default buffers): a page of 200 fragments with UUID keys opens a stream under 6,000 bytes, logs the refs left out with `console.error`, and the server logs a warning with their number | a URL a proxy refuses before Django sees it, retried forever, with no fragment live | [stream.md](stream.md#limits-on-the-connect-path) |
| **catch-up:** a publish between render and connect refreshes exactly that fragment; a page with no publish since render issues **zero** refreshes on connect; a `since` older than `LAST_PUBLISHED_TTL` gets `refresh-all` | refresh-everything on every connect | [stream.md](stream.md#stream-lifecycle) |
| **gone:** a deleted object removes its fragment; a cancelled `lf:gone` keeps it and drops it from the subscription; a 500 sets `data-lf-stale`; repeated 500s are retried at growing intervals up to 60 s, and the first 200 swaps in and clears the mark | showing deleted or revoked data, or a fragment left stale after its view recovers | [client.md](client.md#results) |
| **foreign response** (browser): a refresh answered by a proxy with an unmarked 403, 404 and 200 (a login page), and by the view with 401 and 429, keeps the fragment in place with its content, marks it `data-lf-stale`, and never swaps the login page in. With `htmx.config.responseHandling` set to swap 4xx and 5xx, a marked 403 still fires a cancellable `lf:gone` with the content in place, and a 500's body is not swapped in | a status from something other than the refresh view, deleting live content or swapping a login page into the fragment | [fragments.md](fragments.md#the-refresh-view) |
| **verify** (browser): a write with no `refresh()` is reported within 60 s + T; a publish in transit, a stream that drops during the wait, a 403 on the check, a ref left out of the URL and a ref named in `failed_refs` or `skipped_refs` report nothing | an oracle that cries wolf, or never fires | [client.md](client.md#verify-mode) |
| **navigation** (browser): click five links; no reload loop, no console errors | EventSource reports navigating away like a refused stream | [client.md](client.md#reconnecting) |
| **one EventSource** (browser): the page opens exactly one stream | per-fragment streams exhaust the browser's connection pool | [client.md](client.md#subscribing) |
| **script runs under uvicorn** (browser): the page is served by uvicorn and the client script ran | static files 404 under uvicorn and no server test notices | [fragments.md](fragments.md#the-template-tags) |
| **htmx event order** (browser): every fact the client relies on | the client is built on browser behaviour no server test sees | [client.md](client.md#the-htmx-event-order-this-relies-on) |
| **live lists:** both patterns, including add, delete and move between boards | new items that nothing subscribes to | [recipes.md](recipes.md#live-lists) |
| **widgets** (browser): option B keeps its echarts instance and zoom across three refreshes; `hx-preserve` survives the wrapper's swap; option A keeps at most one live instance per element over 20 refreshes; a gone fragment disposes its chart | lost widget state and leaked instances | [recipes.md](recipes.md#client-side-widgets) |
| **template comments:** no template in the package contains a multi-line `{# … #}` or an unclosed `{% comment %}` | both render as text, with a 200, on every page | — |
| **unpublished write:** in the test project, `QuerySet.update()` refreshes nothing | the honest limit stays true and visible | [index.md](index.md#the-package-in-one-paragraph) |
| **no subscriber:** in `DEBUG`, the memory backend logs a publish that reached no subscriber | a topic nobody lists succeeds silently | [publishing.md](publishing.md) |
| **stream rotation cost:** the rotation target in [capacity](#capacity-and-endurance) holds at 1,000 tabs | a handover that falls back to refresh-all | [stream.md](stream.md#stream-lifecycle) |
