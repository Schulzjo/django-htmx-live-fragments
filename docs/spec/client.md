# The client

A script shipped in the wheel as `static/live_fragments/` and loaded by
`{% live_fragments_js %}`.

htmx makes the request and the swap, as the wrapper's `hx-*` attributes say, so app-wide
htmx hooks (`htmx:configRequest`, `hx-headers`, `hx-indicator`, `htmx.logAll()`) apply to
refreshes too. The client adds routing and one coalescing rule.

## Two htmx behaviours that shape it

- **htmx's `queue:last` drops the trailing refresh.** htmx 2.0.7 queues it on the *old*
  element; the `outerHTML` swap detaches that element, and `issueAjaxRequest` returns
  early for a detached element, so a fragment can end stale after a burst. **So the
  client never triggers a ref whose refresh is in flight**, and never uses htmx's queue.
  `hx-sync="this:replace"` on the wrapper covers anyone who triggers `lf:refresh` by hand:
  htmx aborts the in-flight request and issues the new one instead of queuing it.
- **Events from a detached element never reach a listener on `document`**, and an
  `outerHTML` swap detaches the source element. So completion is observed with a one-time
  listener **on the element itself**, attached before triggering; a detached element still
  delivers events to its own listeners.

**Why:** [client-side coalescing](../decisions/2026-11-07-client-side-coalescing.md)

## Rules

Each rule has a name in bold. Other files cite a rule by its group and name.

### Subscribing

- **Refs.** Build `?f=` from the DOM's `data-lf-fragment` / `data-lf-key` attributes,
  deduplicated, skipping elements marked `data-lf-gone`, in DOM order, and stop before
  the encoded URL would exceed 6,000 bytes. Refs left out are logged with
  `console.error` and counted in `dropped=<n>`
  ([stream.md](stream.md#limits-on-the-connect-path)).
- **Start-up.** On `DOMContentLoaded`, or at once if the document has already loaded. A
  page with no fragments opens no stream. If `window.htmx` is missing, `console.error`
  names the requirement.
- **One EventSource per page**, two only while a handover overlaps them. Opening a stream
  does nothing while one is open or opening, unless it is the new half of a handover, so
  two paths that both reopen ([refused stream and back/forward cache](#reconnecting),
  say) still end with one stream.
- **Fragment set.** A `MutationObserver` on `document.body`, debounced to 50 ms,
  recomputes the ref set after any DOM change: an htmx swap, `hx-boost`, a history
  restore or the app's own JS. If the set differs from the open stream's, run the
  handover ([stream.md](stream.md#stream-lifecycle)).
  - It runs whether or not the old stream is open: if EventSource is retrying it, or a
    reopen is pending, the new stream replaces it, and [`since`](#reconnecting) sets how
    far back it resumes.
  - A change during a handover waits until the new stream is open; then the set is
    recomputed.
  - A set that becomes empty closes the stream; one that stops being empty opens one.
  - An htmx history restore (`htmx:historyRestore`) runs the handover even when the set
    is the same. The restored elements are as old as their snapshot and no request the
    client saw rendered them, so only catch-up from their `data-lf-at` brings them
    current. A restored element marked `data-lf-stale` is refreshed: the snapshot kept
    the mark, and nothing guarantees a retry is still pending for it.

**Why:** [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md), [the client keeps the stream URL short](../decisions/2026-11-07-the-client-keeps-the-stream-url-short.md)

### Refreshing

- **Fan-out.** On `refresh`, refresh each listed ref after 0–250 ms of jitter. On
  `refresh-all`, refresh every ref, each after a random 0–5 s: after a bus outage every
  tab receives it at once, and the spread keeps the server from seeing one burst.
- **One in flight and one pending, per ref.** The state is keyed by the ref string, which
  survives the swap; the element doesn't.

  ```js
  const inFlight = new Set(), dirty = new Set();

  async function refreshRef(ref) {
    if (inFlight.has(ref)) { dirty.add(ref); return; }   // coalesce: remember, don't queue
    inFlight.add(ref);
    try {
      await Promise.all(elementsFor(ref).map(refreshElement));
    } finally {
      inFlight.delete(ref);
      if (dirty.delete(ref)) refreshRef(ref);   // finds the NEW elements in the DOM
    }
  }

  function refreshElement(el) {
    return new Promise((done) => {
      const timer = setTimeout(() => { htmx.trigger(el, "htmx:abort"); done(); }, 30_000);
      el.addEventListener("htmx:afterRequest", function onAfter(e) {   // on the element, not on document
        if (e.detail.elt !== el) return;                 // a nested request bubbled up
        if (replacedBySync(e)) return;                   // wait for the replacing request
        el.removeEventListener("htmx:afterRequest", onAfter);
        clearTimeout(timer);
        onResult(el, e.detail.xhr);                      // see Results: status and LF-Response
        done();
      });
      htmx.trigger(el, "lf:refresh");
    });
  }
  ```

  The 30 s timer keeps a hung request from holding a ref in flight forever.
  `htmx:afterRequest` bubbles, so the listener ignores events whose `detail.elt` isn't
  the element itself; otherwise a nested fragment's refresh, or an `hx-*` button inside
  the fragment, would count as this fragment's result, and a nested 403 would remove the
  whole container.
- **A swap in flight.** Any htmx request whose swap puts a fragment's element on the page
  counts as a refresh in flight for that ref: the client's own refresh of a container,
  an `hx-boost` navigation, the app's own `hx-get`. The client remembers when each ref's
  last `refresh` event arrived (`refresh-all` counts for every ref) and when each htmx
  request was sent. After a swap, every ref with an element in the swapped-in content
  whose last event arrived after that request was sent is refreshed once more: the
  server may have rendered the element before the publish committed, and the ref set
  didn't change, so no handover would catch it up. An event that arrived before the
  request was sent needs nothing: the render read the data after the publish. Both
  times are the browser's, so no clock is compared with the server's. One in flight and
  one pending applies to the extra refresh.

  Content the app inserts without htmx (its own `fetch()` and DOM calls) is outside the
  rule, because the client can't see when that request was sent. Such code triggers
  `lf:refresh` on the fragments it inserted.

**Why:** [client-side coalescing](../decisions/2026-11-07-client-side-coalescing.md)

### Results

The client trusts a status only from the refresh view, which marks every response it
sends with `LF-Response: 1` ([fragments.md](fragments.md#the-refresh-view)).

- **A marked 200.** htmx has swapped in the new wrapper and processed it, so any `hx-*`
  inside keeps working. Nothing more to do. **Only a marked 200 is swapped:** a
  `htmx:beforeSwap` listener on the element sets `shouldSwap = false` for every other
  response. That covers an unmarked 200, such as a login page reached through a proxy's
  redirect (a failure, below), and it holds when the app's
  `htmx.config.responseHandling` swaps 4xx or 5xx responses, as apps do to show form
  errors: without it, an empty 403 would replace the fragment before `lf:gone` could be
  cancelled, and an error page would be swapped in.
- **A marked 403 or 404: the fragment is gone.** Nothing was swapped, so the old element
  is still in place. The client dispatches `lf:gone` on it (it bubbles, is cancellable,
  and `detail` carries `{ref, status}`), then removes it with `htmx.remove()` so htmx's
  cleanup hooks run ([recipes.md](recipes.md#client-side-widgets)). A listener that calls
  `preventDefault()` keeps the element (to show "deleted by someone else", or to fade it
  out); the client marks it `data-lf-gone` and stops subscribing to it. Removal is the
  default because the old content shows deleted data, or data the user may no longer
  see.
- **Anything else is a failure:** a 5xx, a 401, a 429, any other status, any response
  without `LF-Response`, a network error or a timeout.
  - Keep the content and set `data-lf-stale` on the wrapper, for CSS.
  - **Retry until a refresh succeeds or finds the fragment gone:** after a random 3–6 s,
    doubled for each consecutive failure of that ref, up to 60 s. A retry is an ordinary
    refresh of the ref, so one in flight and one pending applies.
  - Any refresh of the ref that succeeds, retried or published, clears the count; its
    swap replaces the wrapper, which clears the mark.
  - A ref whose elements have all left the page stops retrying.
  - **An abort by `hx-sync` is not a failure:** when someone triggers `lf:refresh` by
    hand during the client's refresh, the client ignores the aborted request and waits
    for the one that replaced it.

  So a misbehaving proxy can make a fragment stale, never make it disappear.

**Why:** [a response counts only from the refresh view](../decisions/2026-11-07-a-response-counts-only-from-the-refresh-view.md), [a failed refresh is retried until it succeeds](../decisions/2026-11-07-a-failed-refresh-is-retried-until-it-succeeds.md)

### Reconnecting

- **Refused stream: navigation is not an error, and a refused stream is reopened.**
  EventSource reports navigating away and a refused stream alike (`error` with
  `readyState === CLOSED`, fired before `pagehide`), and never retries after a non-200
  response such as a proxy's 502. So on `CLOSED` the client schedules a reopen in a timer
  and cancels it on `pagehide`: a leaving page takes the timer with it, but a page
  entering the back/forward cache is only frozen, and its timer would fire on return.
  The delay is a random 1–10 s, doubled after each consecutive refusal, up to 60 s. If
  the refused stream was the new half of a handover, the client also closes the old one,
  so its native retry can't open a second stream next to the reopen.
- **Back/forward cache.** On `pageshow` with `event.persisted`, the page is back without
  the stream it closed on `pagehide`, and no DOM change announces it. The client opens a
  stream at once.
- **`since`** is what a new stream resumes from:

  | The new stream | `since` |
  |---|---|
  | is the page's first, or follows one that received no event | the smallest `data-lf-at` on the page |
  | reopens after a refusal or a back/forward cache restore, rotates, retries failed refs, or follows a change that only removed fragments | the `id` of the last event received |
  | follows a change that added elements, while the old stream is open and has reported no `failed_refs` | the smallest `data-lf-at` among the new elements |
  | follows a change that added elements, while the old stream is retrying, waiting to reopen, or holding its id | the older of that `data-lf-at` and the last `id` received |

  - Heartbeats carry ids ([wire-format.md](wire-format.md#frames)), so on a healthy
    stream the last `id` is at most `HEARTBEAT_SECONDS` plus the listener's liveness
    interval (10 s) old, however quiet the page ([wire-format.md](wire-format.md#time)).
  - **New is judged by element, not by ref.** An element is new when it entered the DOM
    after the open stream connected, even if an element for the same ref was already
    there. A history restore replaces every element in the restored region, so all of
    them are new, and `since` is the smallest `data-lf-at` among them. Judged by ref, a
    restore of the same fragments would resume from the last `id` and skip everything
    published since the snapshot was rendered.
  - A skipped ref that came back ([below](#unsubscribed-refs)) counts as a change that
    added elements: its swapped-in element is new.
  - The new elements' `data-lf-at` is a safe `since` for the whole page only while the
    old stream is open and every ref it was given is subscribed: that stream has
    delivered every other ref's publishes up to now. If it is retrying or waiting to
    reopen, nothing delivered the old refs' publishes since its last `id`. If it holds
    its id because a ref raised, that ref's publishes since the client fetched it reached
    no one.

### Unsubscribed refs

`event: warning` names the refs the stream didn't subscribe
([stream.md](stream.md#the-stream-view)). The catch-up frame makes the client fetch each
one; the rules here subscribe the ones that recover.

- **Failed refs** (`failed_refs`: their server code raised) are retried with backoff. The
  client logs them with `console.error`, then:
  - runs the handover after a random 1–10 s, doubled for each consecutive stream that
    reports failed refs, up to 5 minutes. The old stream stays open until then, so every
    other ref stays live;
  - resets the count when a stream opens without reporting any;
  - runs the handover after a random 1–10 s instead of waiting out the delay, and keeps
    the count, when a refresh of a failed ref succeeds after failing (its `data-lf-stale`
    mark clears): the system has recovered. A fragment whose refresh always fails, or
    never fails, never takes this path, so it keeps backing off.
- **Skipped refs** (`skipped_refs`: the name is unknown, the key malformed, or
  `allowed()` false) are subscribed if they come back. The client logs nothing: a deleted
  object or a revoked permission is ordinary.
  - Normally the fetch finds the fragment gone.
  - If a refresh of a named ref gets a marked 200 instead, at once or on a retry after a
    failure, `allowed()` has turned true since the connect, and the fragment is on the
    page with nothing subscribed to it. The client runs the handover after a random
    1–10 s, doubled for each consecutive stream on which a skipped ref came back, up to 5
    minutes. The delay keeps a fragment whose `allowed()` answers the stream and the
    refresh view differently from reconnecting its page in a loop.
  - `since` is the swapped-in element's `data-lf-at` ([above](#reconnecting)), so the new
    stream catches up whatever was published since that fetch.

**Why:** [a raising ref is retried with backoff](../decisions/2026-11-07-a-raising-ref-is-retried-with-backoff.md), [skipped refs are refreshed](../decisions/2026-11-07-skipped-refs-are-refreshed.md)

### Verify mode

`{% live_fragments_js verify=True %}` checks that the page is as fresh as a fresh render.
While the tab is visible, every 60 s, the client:

1. **Picks** one random wrapper that has `data-lf-version`, whose ref the open stream
   subscribes (not left out of its URL, and not named in `failed_refs` or
   `skipped_refs`), with no refresh in flight or pending and no `data-lf-stale` or
   `data-lf-gone` mark, and records its version.
2. **Fetches** the wrapper's `hx-get` URL with a plain `fetch()` (same origin, with
   credentials), outside htmx: nothing is swapped and the per-ref state is untouched.
   Anything but a marked 200 ends the check; the refresh path handles gone and failing
   fragments.
3. **Compares** the response's `data-lf-version` with the recorded one. If they are
   equal, the fragment is fresh. The response is parsed inside a `<template>`, as htmx
   parses it, so a `<tr>` wrapper survives.
4. Otherwise **waits** T, 15 s ([acceptance.md](acceptance.md#the-freshness-invariant)).
   If the stream dropped during the wait, the check is discarded: the invariant allows
   staleness while the system is unhealthy.
5. **Reports**, if a stream was open throughout and an element for the ref still shows
   the recorded version: a `console.error` naming the ref, both versions and the wait,
   and saying the cause is a write that didn't call `refresh()` or a package bug.

Versions are compared, not HTML, because Django masks the CSRF token differently on every
render.

**Why:** [verify mode](../decisions/2026-11-07-verify-mode.md)

## The htmx event order this relies on

Browser facts no server test can see, verified in a browser before the client relies on
them:

- `htmx:afterRequest` arrives on the source element after an `outerHTML` swap has detached
  it;
- it also arrives for 4xx, 5xx, network errors and `htmx:abort`, with status `0` where
  there is no response;
- an abort by `hx-sync="this:replace"` can be told apart from a network error, and the
  replacing request's `htmx:afterRequest` arrives on the same element;
- `htmx:beforeSwap` fires on the element for a 200, and for a 4xx or 5xx that
  `htmx.config.responseHandling` is set to swap; `shouldSwap = false` leaves the element
  in place, and its `htmx:afterRequest` still arrives;
- response headers are readable from `e.detail.xhr` in both events;
- for any htmx request, a boosted navigation included, `htmx:beforeRequest` and
  `htmx:beforeSwap` reach a listener on `document` and carry the same `detail.xhr`, and
  the swapped-in elements can be found once the swap is done ([a swap in
  flight](#refreshing));
- with `hx-target`, `hx-select`, `hx-confirm` and `hx-push-url` set on `<body>`, a refresh
  still swaps the wrapper itself, without a dialog or a history entry; and an `hx-post`
  button inside a fragment, with no attributes of its own, swaps its own `innerHTML` and
  is not aborted by a refresh of the fragment
  ([fragments.md](fragments.md#one-render-path));
- `htmx:historyRestore` reaches a listener on `document` after a restore from htmx's
  cache and after one fetched from the server, and the restored elements keep the
  `data-lf-at` they were rendered with;
- a wrapper that is a `<tr>` inside a `<tbody>`, or an `<li>` inside a `<ul>`, is swapped
  in place by an `outerHTML` swap ([fragments.md](fragments.md#livefragment), `tag`);
- nested fragments survive a container swap;
- `hx-*` inside a swapped fragment keeps working.

If the first two don't hold, the fallback is `htmx.ajax("GET", url, {source: el, target:
el, swap: "outerHTML"})`, whose promise settles when the request ends. The `hx-*`
attributes stay either way.
