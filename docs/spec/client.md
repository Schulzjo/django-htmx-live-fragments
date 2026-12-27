# The client

A script shipped in the wheel as `static/live_fragments/client.js` and loaded by
`{% live_fragments_js %}`, whose attributes configure it
([fragments.md](fragments.md#the-template-tags)).

htmx makes the request and the swap, as the wrapper's `hx-*` attributes say, so app-wide
htmx hooks (`htmx:configRequest`, `hx-headers`, `hx-indicator`, `htmx.logAll()`) apply to
refreshes too. The client adds routing and one coalescing rule.

## Two htmx behaviours that shape it

- **htmx's `queue:last` drops the trailing refresh.** htmx 2.0.7 queues it on the *old*
  element; the `outerHTML` swap detaches that element, and `issueAjaxRequest` returns
  early for a detached element, so a fragment can end stale after a burst. **So the
  client never triggers a ref whose refresh is in flight**, and never uses htmx's queue.
  An `lf:refresh` the app triggers by hand doesn't reach htmx either: the client takes it
  over and runs it as its own refresh ([refreshing](#refreshing), "by hand").
- **An element detached before its response arrives gets `htmx:afterRequest` only on
  itself.** A swap that detaches it later is followed by a second `htmx:afterRequest` on
  an ancestor still on the page ([the htmx event order](#the-htmx-event-order-this-relies-on)),
  but a nested fragment whose container was swapped while its request was in flight has
  none, so its result never reaches `document`. So completion is observed with a one-time
  listener **on the element itself**, attached before triggering; a detached element still
  delivers events to its own listeners.

**Why:** [client-side coalescing](../decisions/2026-11-07-client-side-coalescing.md)

## Rules

Each rule has a name in bold. Other files cite a rule by its group and name.

### Subscribing

- **Refs.** Build `?f=` from the DOM's `data-lf-fragment` / `data-lf-key` attributes,
  deduplicated, skipping elements marked `data-lf-gone`, in DOM order, and stop before
  the encoded URL would exceed `URL_BUDGET`. Refs left out are logged with
  `console.error` and counted in `dropped=<n>`
  ([stream.md](stream.md#limits-on-the-connect-path)).
- **Start-up.** On `DOMContentLoaded`, or at once if the document has already loaded. A
  page with no fragments opens no stream. If `window.htmx` is missing, `console.error`
  names the requirement and the script does nothing more. The script reads its
  configuration from its own script element. If `document.currentScript` isn't a
  `<script>` element (an element in the page named `currentScript` shadows it), the
  script logs this with `console.error` and does nothing more. A second run in one
  document (the tag twice, or in `<body>` of an `hx-boost` page) logs this with
  `console.error` and does nothing more; the first run goes on.
- **One EventSource per page**, two only while a handover overlaps them. Opening a stream
  does nothing while one is open or opening, unless it is the new half of a handover, so
  two paths that both reopen ([refused stream and back/forward cache](#reconnecting),
  say) still end with one stream.
- **One handover at a time.** A handover asked for while another's new stream is
  connecting (by a set change, a history restore, `rotate`, or a failed-ref or came-back
  timer, [below](#unsubscribed-refs)) waits for that stream's `open`. Then it runs only if
  the ref set differs from the new stream's or an element on the page is still new
  ([reconnecting](#reconnecting), "since"). Any stream that opens while no element on the
  page is new cancels the pending failed-ref and came-back timers; its own
  `event: warning` arms them again.
- **Fragment set.** A `MutationObserver` on `document.body` recomputes the ref set after
  any DOM change: an htmx swap, `hx-boost`, a history restore, the app's own JS, or an
  element marked `data-lf-gone` ([results](#results)). It runs 50 ms after the first
  change since it last ran: changes close together are taken at once, and a page that
  never stops changing is still read. The set is the refs the URL would carry, as built by
  [refs](#subscribing): a ref left out to fit the budget is not in it. If it differs
  from the open stream's, run the handover ([stream.md](stream.md#stream-lifecycle)).
  - It runs whether or not the old stream is open: if EventSource is retrying it, or a
    reopen is pending, the new stream replaces it, and [`since`](#reconnecting) sets how
    far back it resumes.
  - A set that becomes empty closes the stream; one that stops being empty opens one.
  - An htmx history restore (`htmx:historyRestore`) runs the handover even when the set
    is the same. The restored elements are as old as their snapshot and no request the
    client saw rendered them, so only catch-up from their `data-lf-at` brings them
    current. The event only arms the handover; the next DOM change that brings fragment
    elements in runs it, so `since` is computed from the restored content. With
    `htmx.config.globalViewTransitions` on, htmx 2.0.5 and later fires the event before
    the swap has run, however long the transition takes to start: the handover then waits
    for that swap, and a fragment that arrives before it doesn't count as restored. A restored element marked `data-lf-stale` is refreshed: the
    snapshot kept the mark, and nothing guarantees a retry is still pending for it.

**Why:** [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md), [the client keeps the stream URL short](../decisions/2026-11-07-the-client-keeps-the-stream-url-short.md)

### Refreshing

- **Fan-out.** On `refresh`, refresh each listed ref after 0–250 ms of jitter. On
  `refresh-all`, refresh every ref on the page, those the stream doesn't subscribe
  included, each after a random 0–5 s: after a bus outage every
  tab receives it at once, and the spread keeps the server from seeing one burst.
- **One in flight and one pending, per ref.** The state is keyed by the ref string, which
  survives the swap; the element doesn't.

  ```js
  const inFlight = new Set(), dirty = new Set();
  let dispatching = null;                                // the wrapper the client is triggering ("by hand")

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
      let xhr = null;                                    // the request this element made
      const onBefore = (e) => { if (e.detail.elt === el) xhr = e.detail.xhr; };
      const onAfter = (e) => {
        if (e.detail.xhr !== xhr) return;                // another request's result, bubbled or re-fired here
        finish(e.detail.xhr);
      };
      const finish = (result) => {
        el.removeEventListener("htmx:beforeRequest", onBefore);
        el.removeEventListener("htmx:afterRequest", onAfter);
        clearTimeout(timer);
        onResult(el, result);                            // see Results: status and LF-Response; null is a failure
        done();
      };
      const timer = setTimeout(() => {
        finish(null);                                    // a failure, whatever htmx fires or doesn't
        if (xhr) xhr.abort();                            // after finish removed the listeners
      }, 30_000);
      el.addEventListener("htmx:beforeRequest", onBefore);
      el.addEventListener("htmx:afterRequest", onAfter); // on the element, not on document
      htmx.process(el);                                  // a swapped-in element has no trigger listener until htmx settles
      dispatching = el;                                  // dispatch is synchronous
      try { htmx.trigger(el, "lf:refresh"); } finally { dispatching = null; }
    });
  }
  ```

  The pending refresh finds the new elements because the wrapper's swap is synchronous:
  htmx has swapped before it fires `htmx:afterRequest`
  ([fragments.md](fragments.md#one-render-path)). It has not initialised them yet: htmx
  attaches an element's `hx-trigger` listener when the swap settles, 20 ms later by
  default (`htmx.config.defaultSettleDelay`), and `lf:refresh` on an element without
  that listener issues no request. **So the client calls `htmx.process(el)` before every
  `lf:refresh` it triggers:** for the pending refresh, for the extra refresh after a swap
  in flight, and for an event whose jitter ends inside the settle window of whatever
  swap brought the element in. htmx's own settle step then initialises the element
  again, because removing `htmx-added` changed its attributes: it replaces the trigger
  listener, so there is still one, and it clears what htmx knew about the element,
  including the request just issued. `htmx.process()` on a fragment does the same to
  anything inside it with a request in flight, which carries `htmx-request`. The
  request itself goes on and its response is swapped as usual, but htmx can no longer
  abort it. So **the 30 s timer ends the wait itself**, as a failure
  ([results](#results)), and then aborts the request, the `xhr` the client took from
  `htmx:beforeRequest`, not through `htmx:abort`. It doesn't wait for an
  `htmx:afterRequest`, which comes only for a request that was sent: a request an app
  cancelled in `htmx:beforeRequest` never brings one. So a hung or cancelled request
  neither holds a ref in flight forever nor ends without a retry.

  `htmx:afterRequest` bubbles, and once a swap has detached the element that made a
  request, htmx fires it a second time on the nearest ancestor still on the page, with
  that ancestor as `detail.elt`. So the listener knows its own result by the request, not
  by `detail.elt`: it keeps the `xhr` of the `htmx:beforeRequest` whose `detail.elt` is
  the element itself (htmx fires that event once, on the requesting element, while it is
  attached) and ignores every `htmx:afterRequest` that carries another. Otherwise a nested
  fragment's refresh, or an `hx-*` button inside the fragment, would count as this
  fragment's result: a nested 403 would remove the whole container, and a nested 200
  would end its wait with its own result unseen.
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

  That holds for a response rendered after its request was sent, which the refresh
  view's always is (`never_cache`). A boosted navigation or an app's `hx-get` can be
  answered from a cache (`cache_page`, a CDN, a service worker) with an older render. So
  after a swap whose response is not the refresh view's, the client also refreshes once
  more every ref with an element in the swapped-in content whose `data-lf-at` is older
  than the last `id` ([reconnecting](#reconnecting)). Both are server times, so a cached render is recognised
  without the browser's clock. Two limits:

  - An id lags the clock by up to `LIVENESS_INTERVAL` on a healthy stream, and hosts'
    clocks may differ by 3 s ([wire-format.md](wire-format.md#time)). **A render cached
    in the `LIVENESS_INTERVAL` + 3 s (13 s) before a publish** can therefore be newer than
    the last `id`: it is swapped in without that publish, and stays behind until the
    topic is published again ([acceptance.md](acceptance.md#the-freshness-invariant)).
  - A fresh render can look older than the last `id`: where two workers' clocks differ,
    or when a frame arrives while the request is under way, with an id later than the
    request's start. Its fragments are then refreshed once more than needed. Under
    `MemoryBackend`, whose ids don't lag, that is the usual case for an app view that
    publishes and also answers with fragments.

  Content the app inserts without htmx (its own `fetch()` and DOM calls) is outside the
  rule, because the client can't see when that request was sent. Such code calls
  `htmx.process()` on what it inserted, as for any `hx-*` markup added outside htmx,
  and then triggers `lf:refresh` on the fragments in it ("by hand", below).
- **By hand.** App code refreshes a fragment by triggering `lf:refresh` on its wrapper
  (`htmx.trigger(el, "lf:refresh")`). A capture-phase listener on `document` stops every
  `lf:refresh` dispatched on a wrapper or inside one before htmx sees it, except the one
  the client is dispatching itself (dispatch is synchronous, so the client knows its own
  by the target), and refreshes instead the ref of the nearest wrapper at or above the
  target, the one `consume` would have stopped it at. That includes the event htmx
  dispatches for an `HX-Trigger: lf:refresh` header on a response to a request made
  inside a fragment. A refresh by hand is then an
  ordinary refresh: one in flight and one pending, [results](#results) and retries apply
  to it, and it never runs next to the client's own.
  It always swaps, also when the version is unchanged ([results](#results)): the app asks for it
  because the page is out of date in a way the version doesn't say, such as text that depends on
  the time. That holds for the refresh that runs for it, if it had to wait or was retried.

**Why:** [client-side coalescing](../decisions/2026-11-07-client-side-coalescing.md)

### Results

The client trusts a status only from the refresh view, which marks every response it
sends with `LF-Response: 1` ([fragments.md](fragments.md#the-refresh-view)).

- **A marked 200.** Unless one of
  the next two rules keeps the element, htmx has swapped in the new wrapper, and initialises it when the swap
  settles, so any `hx-*` inside keeps working. Nothing more to do. **Only a marked 200 is swapped:** a
  `htmx:beforeSwap` listener on the element sets `shouldSwap = false` for every other
  response to the element's own request, which it knows by `detail.xhr`
  ([refreshing](#refreshing)). The event bubbles, so the `htmx:beforeSwap` of an `hx-post`
  button or a nested fragment inside the wrapper reaches the listener too, and is left
  alone. The guard covers an unmarked 200, such as a login page reached through a proxy's
  redirect (a failure, below), and it holds when the app's
  `htmx.config.responseHandling` swaps 4xx or 5xx responses, as apps do to show form
  errors: without it, an empty 403 would replace the fragment before `lf:gone` could be
  cancelled, and an error page would be swapped in. One exception: htmx's
  `response-targets` extension runs after the listener and overrules it
  ([recipes.md](recipes.md#htmx-inside-a-fragment)).
- **An unchanged version is not swapped.** When the element and the marked 200 both carry
  `data-lf-version` and the two are equal, the client keeps the element, and with it what the
  user typed, opened or focused: the `htmx:beforeSwap` listener sets `shouldSwap = false`. The
  refresh has succeeded all the same. The kept element takes the response's `data-lf-at` and
  loses `data-lf-stale`, and that of a skipped ref that came back is new, as the swapped-in one
  would be ([unsubscribed refs](#unsubscribed-refs)). Fragments nested in it stay as they are:
  each has its own refreshes. A refresh by hand swaps whatever the version
  ([refreshing](#refreshing), "by hand").
- **An app may cancel the swap of a marked 200** by setting `shouldSwap = false` in its own
  `htmx:beforeSwap` listener, to leave alone what the user is working on. The client counts the
  refresh as succeeded and clears `data-lf-stale`, but leaves `data-lf-at` as it was, since the
  content is no newer. The app triggers `lf:refresh` once the user is done.
- **`HX-*` headers are honoured on every response.** htmx acts on `HX-Redirect`,
  `HX-Refresh`, `HX-Location` and `HX-Trigger` before it fires `htmx:beforeSwap`, so the
  guard doesn't stop them, as for every other htmx request of the app: a middleware that
  answers an expired session with `HX-Redirect` to the login page sends the tab there.
- **A marked 403 or 404: the fragment is gone.** Nothing was swapped, so the old element
  is still in place. Gone is ordinary, not an error: for these two the `htmx:beforeSwap`
  listener also sets `detail.isError = false`, so htmx fires no `htmx:responseError` or
  `htmx:error`, writes nothing to the console, and reports the request as successful in
  `htmx:afterRequest`. The client dispatches `lf:gone` on it (it bubbles, is cancellable,
  and `detail` carries `{ref, status}`), then removes it with a `delete` swap,
  `htmx.swap(el, "", {swapStyle: "delete", transition: false})`, so htmx's cleanup runs
  ([recipes.md](recipes.md#client-side-widgets)); `htmx.remove()` would only detach it.
  `transition: false` does what the wrapper's `transition:false` does for a refresh:
  with `htmx.config.globalViewTransitions` on, the removal would otherwise wait for a
  view transition and be animated.
  A listener that calls
  `preventDefault()` keeps the element (to show "deleted by someone else", or to fade it
  out); the client marks it `data-lf-gone`. No refresh reaches a marked element again,
  whether an event, a retry or a refresh by hand asks for it: the client finds a ref's
  elements among the unmarked ones. The mark changes the fragment set
  ([subscribing](#subscribing)), so the handover drops the ref unless an unmarked element
  still has it. Removal is the
  default because the old content shows deleted data, or data the user may no longer
  see.
  After Back, an element restored with the mark keeps it, and no second `lf:gone` is
  dispatched. An app that shows a message looks for `[data-lf-gone]` in the restored page.
- **Anything else is a failure:** a 5xx, a 401, a 429, any other status, any response
  without `LF-Response`, a network error or a timeout (the client's 30 s timer).
  - Keep the content and set `data-lf-stale` on the wrapper, for CSS.
  - **Retry until a refresh succeeds or finds the fragment gone:** after a random 3–6 s,
    doubled for each consecutive failure of that ref, up to 60 s. A retry is an ordinary
    refresh of the ref, so one in flight and one pending applies.
  - Any refresh of the ref that succeeds, retried or published, clears the count; its
    swap replaces the wrapper, which clears the mark.
  - A ref whose elements have all left the page stops retrying.

  So a misbehaving proxy can make a fragment stale, never make it disappear.

**Why:** [a response counts only from the refresh view](../decisions/2026-11-07-a-response-counts-only-from-the-refresh-view.md), [a failed refresh is retried until it succeeds](../decisions/2026-11-07-a-failed-refresh-is-retried-until-it-succeeds.md), [an unchanged version is not swapped](../decisions/2026-12-24-an-unchanged-version-is-not-swapped.md)

### Reconnecting

- **Refused stream: navigation is not an error, and a refused stream is reopened.**
  EventSource reports navigating away and a refused stream alike (`error` with
  `readyState === CLOSED`, fired before `pagehide`), and never retries after a non-200
  response such as a proxy's 502. So on `CLOSED` the client schedules a reopen in a timer
  and cancels it on `pagehide`: a leaving page takes the timer with it, but a page
  entering the back/forward cache is only frozen, and its timer would fire on return.
  The delay is a random 1–10 s, doubled after each consecutive refusal, up to 60 s. If
  the refused stream was the new half of a handover, the client also closes the old one,
  so its native retry can't open a second stream next to the reopen; the reopen resumes
  from where the handover would have ("since", below).
- **Back/forward cache.** On `pageshow` with `event.persisted`, the page is back without
  the stream it closed on `pagehide`, and no DOM change announces it. The client opens a
  stream at once.
- **Silent stream.** EventSource has no idle timeout: a connection whose close never
  reaches the browser (a lost network path, a NAT that forgot it, a frozen host) stays
  open with nothing arriving. The stream sends an event at least every
  `HEARTBEAT_SECONDS`, which the script tag carries
  ([fragments.md](fragments.md#the-template-tags)), so when nothing has arrived on an open
  stream for twice that since it opened or since its last event, the client closes it
  and opens a new one at once. A connect is held to the same limit, EventSource's own
  retries included: it has no timeout for one either. So a stream that has neither opened
  nor been refused twice `HEARTBEAT_SECONDS` after the client created it, or after an `error` that left it
  `CONNECTING` (EventSource sends the retry's request after that event and the `retry:`
  delay, and fires nothing more until `open`), is closed and requested again at once,
  with the `since` its elements call for now. The wait is the pacing, so no backoff is added. If it was the
  new half of a handover, the old stream stays open meanwhile.
- **`since`** is what a new stream resumes from:

  | The new stream | `since` |
  |---|---|
  | opens before any stream on the page has opened | the smallest `data-lf-at` on the page |
  | reopens after a refusal or a back/forward cache restore, replaces a silent stream, rotates, retries failed refs, or follows a change that only removed fragments, while no element on the page is new | the last `id` |
  | opens while an element on the page is new: after a change that added elements, or after the stream that was to cover them was refused | the smallest `data-lf-at` among the new elements; or the last `id`, if that is older and an element that is not new remains on the page |

  - **The last `id`** is the `id` of the last event received, except that the first `open`
    of each stream the client creates sets it to that stream's `since`, the id its first
    frame will carry. EventSource's own reconnect leaves it as it is: it sends the last `id`
    as `Last-Event-ID`, which its first frame then carries. `open` can come before any
    frame (Chromium and WebKit fire it on the headers), and the elements
    stop being new then; a stream that dies before its first frame is resumed from what it
    was opened for, not from the old stream's id, which says nothing about its new
    elements.
  - Heartbeats carry ids ([wire-format.md](wire-format.md#frames)), so on a healthy
    stream, from its catch-up frame or first heartbeat on, the last `id` is at most
    `HEARTBEAT_SECONDS` + `LIVENESS_INTERVAL` old, however quiet the page
    ([wire-format.md](wire-format.md#time)).
  - **New is judged by element, not by ref.** An element is new until a stream has
    opened whose URL was built while the element was on the page, even if an element for
    the same ref was already there. So the elements a handover was for are still new
    when its stream is refused, and the reopen resumes from them, not from the old
    stream's last `id`, which went on advancing while the new stream was connecting. An
    element that arrives during a handover, after the new stream's URL was built, is new
    to that stream. A refresh is not such a change: the wrapper it swaps in, and each
    fragment nested in it, takes the place of the element for the same ref that it
    replaced, and is new only if that one was. The stream that covered the old element
    covers this one, and [a swap in flight](#refreshing) catches a publish that raced
    the render, so a rotation of a page that has refreshed still resumes from the last
    `id`. A history restore replaces every element in the restored region, so all of
    them are new, and `since` reaches back to the smallest `data-lf-at` among them. Judged by ref, a
    restore of the same fragments would resume from the last `id` and skip everything
    published since the snapshot was rendered.
  - A skipped ref that came back ([below](#unsubscribed-refs)) counts as a change that
    added elements: its swapped-in element is new.
  - So does an element whose ref the old stream didn't subscribe because it was left out
    of the URL or dropped over the ref cap ([subscribing](#subscribing), "refs"): it has
    been covered by no stream since it rendered, so a change that lets it in, even one
    that only removed other fragments, counts as one that added it.
  - The last `id` counts even while the old stream is open, because an open stream
    hasn't necessarily delivered everything up to now. While its worker's bus connection
    stalls, it stays open and its ids stop ([wire-format.md](wire-format.md#time)); while
    it holds its id because a ref raised, that ref's publishes reach no one; a silent
    stream delivers nothing. If it is retrying or waiting to reopen, nothing delivered
    the old refs' publishes since its last `id`. Only that `id` says how far the old
    stream delivered. When no element that is not new remains (a boosted navigation
    replaced them all, or the page had no fragments for a while), there are no old refs
    to vouch for, and the last `id` is left out: it would only re-fetch fragments that
    were just rendered. The price is the rotation's: on a healthy stream, the refs
    published shortly before the change are refreshed again
    ([stream.md](stream.md#stream-lifecycle)).

**Why:** [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md), [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md)

### Unsubscribed refs

`event: warning` names the refs the stream didn't subscribe, and the stream sends the
client to fetch each one ([stream.md](stream.md#the-stream-view)); the rules here
subscribe the ones that recover.

- **Failed refs** (`failed_refs`: their server code raised) are retried with backoff. The
  client logs them with `console.error`, then:
  - runs the handover after a random 1–10 s, doubled for each consecutive stream that
    reports failed refs, up to 5 minutes. The old stream stays open until then, so every
    other ref stays live;
  - resets the count when a stream reports none: at its first event after the first
    frame that isn't an `event: warning` naming failed refs, or at its end if that comes
    first;
  - runs the handover after a random 1–10 s instead of waiting out the delay, and keeps
    the count, when a refresh of a failed ref succeeds after failing (its `data-lf-stale`
    mark clears): the system has recovered. A fragment whose refresh always fails, or
    never fails, never takes this path, so it keeps backing off. That includes a ref whose
    fetch succeeds at once because the system recovered between the connect and the
    fetch: it is current, and is subscribed when the backoff runs out.
- **Skipped refs** (`skipped_refs`: the name is unknown, the key malformed, or
  `allowed()` false) are subscribed if they come back. The client logs nothing: a deleted
  object or a revoked permission is ordinary.
  - Normally the fetch finds the fragment gone.
  - If a refresh of a named ref gets a marked 200 instead, at once or on a retry after a
    failure, `allowed()` has turned true since the connect, and the fragment is on the
    page with nothing subscribed to it. The client runs the handover after a random
    1–10 s, doubled for each consecutive stream on which a skipped ref came back, up to 5
    minutes. The delay keeps a fragment whose `allowed()` answers the stream and the
    refresh view differently from reconnecting its page in a loop. A stream that ends
    without a skipped ref having come back on it resets the count.
  - `since` is the older of the swapped-in element's `data-lf-at` and the last `id`
    ([above](#reconnecting)), so the new stream catches up whatever was published since
    that fetch.

**Why:** [a raising ref is retried with backoff](../decisions/2026-11-07-a-raising-ref-is-retried-with-backoff.md), [skipped refs are refreshed](../decisions/2026-11-07-skipped-refs-are-refreshed.md)

### Verify mode

`{% live_fragments_js verify=True %}` checks that the page is as fresh as a fresh render.
While the tab is visible, every 60 s, unless the last check is still waiting (step 4),
the client:

1. **Picks** the next wrapper in turn among those that have `data-lf-version`, whose ref
   the open stream subscribes (not left out of its URL, not among the last
   `dropped_refs` distinct refs of its URL, which the stream drops over its cap, and not
   named in `failed_refs` or `skipped_refs`), with no refresh in flight or pending and no
   `data-lf-stale` or `data-lf-gone` mark: the first in DOM order whose ref it hasn't
   checked in the current round. When every such ref has been checked, the next round
   starts. It records the wrapper's version.
2. **Fetches** the wrapper's `hx-get` URL with a plain `fetch()` (same origin, with
   credentials), outside htmx: nothing is swapped and the per-ref state is untouched.
   Anything but a marked 200 ends the check; the refresh path handles gone and failing
   fragments.
3. **Compares** the response's `data-lf-version` with the recorded one. If they are
   equal, the fragment is fresh. The response is parsed inside a `<template>`, as htmx
   parses it, so a `<tr>` wrapper survives.
4. Otherwise **waits** T ([acceptance.md](acceptance.md#the-freshness-invariant)),
   and then until the stream has sent an `id` more than `CATCH_UP_MARGIN` later than the
   fetched response's `data-lf-at`. Both are server times, and `CATCH_UP_MARGIN` is the
   allowance catch-up makes for a slow publish and the hosts' clocks
   ([wire-format.md](wire-format.md#time)). Such an `id` says the stream has delivered
   everything published before the check read the fragment; on a healthy stream it
   arrives within **`HEARTBEAT_SECONDS` + `LIVENESS_INTERVAL` + `CATCH_UP_MARGIN` of the
   fetch, 40 s by default**. An open
   stream alone says nothing: during a bus outage, a stall on the worker's bus
   connection, or while the stream holds its id, it stays open and its ids stand still.
   The check is discarded if the stream changed during the wait (it dropped, or a
   rotation or handover replaced it), or if no such `id` has
   arrived 5 s after that healthy-stream bound (45 s by default): the invariant allows staleness while
   the system is unhealthy.
5. **Reports**, if an element for the ref still shows the recorded version, with no
   refresh of the ref in flight or pending and no `data-lf-stale` mark (a refresh that
   is failing or still under way is the refresh path's to finish): a `console.error` naming the ref, both versions and the wait,
   and saying the cause is a write that didn't call `refresh()` or a package bug.

Each round checks the refs in DOM order, so with n refs to pick from, a ref is checked
again at most n checks later: on a page that stays the same, a write with no `refresh()`
is reported within **n × 60 s plus that wait** while the tab is visible.

Versions are compared, not HTML, because Django masks the CSRF token differently on every
render.

**Why:** [verify mode](../decisions/2026-11-07-verify-mode.md)

### Boosted links and forms

The wrapper keeps nine attributes from the fragment's content
([fragments.md](fragments.md#one-render-path)). `hx-boost` is not one of them, so a page's
`hx-boost` reaches a link inside a fragment and its `hx-target` doesn't, and htmx swaps a
boosted element without a target into `<body>`: the whole page, layout included.

- **The page's values.** For a boosted link or form inside a fragment, the client finds
  `hx-target`, `hx-swap` and `hx-select` as htmx would without the wrappers: each from the
  nearest element that sets it, the link itself included, and none past an ancestor whose
  `hx-disinherit` names it. `this` is the element that declares it, and a relative
  selector (`closest …`, `find …`) starts at the link. The request's `HX-Target` header
  names the same target.
- **When.** The values are read when the request is made, so a refresh that replaces the
  link before the response arrives doesn't change where it lands. The page's elements are
  not modified.
- **What comes first.** A value htmx takes from elsewhere wins as usual: `HX-Retarget`,
  `HX-Reswap` and `HX-Reselect` in the response, `htmx.config.responseHandling`, and an
  explicit target, swap or select given to `htmx.ajax()`.
- **No match.** If the page's `hx-target` matches nothing, no request is made and
  `htmx:targetError` fires on the link, as for any link on the page.
- **Everything else is left to htmx:** elements that aren't boosted, the other six
  attributes, and every element under `htmx.config.disableInheritance`, where a wrapper
  stops nothing.

**Why:** [the wrapper is closed to htmx inheritance](../decisions/2026-11-07-the-wrapper-is-closed-to-htmx-inheritance.md)

## The htmx event order this relies on

Browser facts no server test can see, verified in a browser before the client relies on
them:

- `htmx:afterRequest` arrives on the source element after an `outerHTML` swap has detached
  it, also with `htmx.config.globalViewTransitions = true` and a non-zero
  `htmx.config.defaultSwapDelay`, which the wrapper's `transition:false swap:0s` override;
- it also arrives for 4xx, 5xx, network errors and `htmx:abort`, with status `0` where
  there is no response;
- after a swap has detached the requesting element, `htmx:afterRequest` arrives a second
  time on its nearest attached ancestor, with that ancestor as `detail.elt` and the same
  `detail.xhr`; `htmx:beforeRequest` fires once, on the requesting element, with the
  `detail.xhr` that both `htmx:afterRequest` events carry ([refreshing](#refreshing));
- `lf:refresh` triggered on a nested fragment's wrapper issues that wrapper's request and
  no other: `consume` stops it before the wrappers around it;
- an element swapped in has no trigger listener until its swap settles
  (`htmx.config.defaultSettleDelay`, 20 ms by default): `lf:refresh` triggered on it
  before then issues no request. After `htmx.process(el)` it issues one, and the settle
  step that follows doesn't make a later trigger issue two. That settle step makes htmx
  forget the request: `htmx:abort` on the element then aborts nothing, and a second
  `lf:refresh` runs next to it. `htmx.process()` on a fragment does the same to
  a nested fragment with a request in flight ([refreshing](#refreshing));
- a `delete` swap through `htmx.swap()` with `transition: false` fires
  `htmx:beforeCleanupElement` on the element and on every element inside it, then
  removes it, before the call returns, also with
  `htmx.config.globalViewTransitions = true`; `htmx.remove()` fires nothing;
- an `lf:refresh` dispatched on an element inside a wrapper bubbles to the wrapper and
  issues its request; one that a capture-phase listener on `document` stops, on the
  wrapper or inside it, issues no request, and one it lets through issues the wrapper's
  request ([refreshing](#refreshing), "by hand");
- `htmx:beforeSwap` fires on the element for every response, with `detail.shouldSwap`
  false where htmx would not swap it (a 4xx or 5xx, unless
  `htmx.config.responseHandling` says otherwise); `shouldSwap = false` leaves the element
  in place, and its `htmx:afterRequest` still arrives. The `htmx:beforeSwap` of a request
  made inside the fragment reaches a listener on the wrapper too, with that request's
  `detail.xhr` ([results](#results));
- `detail.isError = false`, set in `htmx:beforeSwap` for a 403 or 404, keeps htmx from
  firing `htmx:responseError` and `htmx:error` and from writing to the console, and the
  request's `htmx:afterRequest` carries `detail.successful` ([results](#results));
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
- for a boosted request, `htmx:configRequest`, `htmx:beforeRequest` and `htmx:beforeSwap`
  carry the same request configuration, with `boosted` true; `detail.target` set in
  `htmx:beforeRequest`, and `detail.swapOverride` and `detail.selectOverride` set in
  `htmx:beforeSwap`, decide the swap ([boosted links and
  forms](#boosted-links-and-forms));
- `htmx:historyRestore` reaches a listener on `document` for a restore from htmx's
  cache and for one fetched from the server, and the restored elements keep the
  `data-lf-at` they were rendered with. The restored content is in the DOM when the event
  fires, except with `htmx.config.globalViewTransitions = true` on htmx 2.0.5 and later,
  where it arrives as a DOM change after the event ([subscribing](#subscribing),
  "fragment set"). There `htmx:beforeTransition` fires on the history element right before
  the event, and `htmx:afterSwap` on it once the content is in, both without the `xhr` in
  `detail` that a request's swap has;
- a wrapper that is a `<tr>` inside a `<tbody>`, or an `<li>` inside a `<ul>`, is swapped
  in place by an `outerHTML` swap ([fragments.md](fragments.md#livefragment), `tag`);
- nested fragments survive a container swap;
- `hx-*` inside a swapped fragment keeps working.

If the first two don't hold, the fallback is `htmx.ajax("GET", url, {source: el,
target: el, swap: "outerHTML transition:false swap:0s"})`, whose promise settles when the
request ends. The `hx-*`
attributes stay either way.
