# Coalescing is a client rule: one refresh in flight and one pending, per ref

Status: accepted · Supersedes: — · Superseded by: — · Revisit: the socket-traffic numbers from the capacity tests

## Context

A burst of publishes to one topic must not cause a burst of identical refreshes, and must
never lose the last one: coalescing may delay an update, it must never drop it.

## Decision

The client holds, per ref, at most one refresh in flight and one pending. A refresh
arriving while one is in flight marks the ref dirty; when the in-flight one completes, the
ref is refreshed once more. The state is keyed by the ref string, which survives the swap.
The server sends every message. An `lf:refresh` the app triggers by hand goes the same
way: the client stops it before htmx sees it and refreshes the ref itself, so it is
coalesced, and its result handled, like any other refresh.

Any htmx request whose swap carries a fragment's element is in flight for that ref in the
same sense: a container's refresh, a boosted navigation, an app request. A ref whose
refresh event arrived after such a request was sent is refreshed once more after its swap.
The swapped-in element may be older than the publish, and with the ref set unchanged no
handover follows to catch it up.

Of the options considered, it is the only one that never drops the trailing refresh and
needs no background task per connection.

## Alternatives

- **htmx's `throttle:` on the trigger.** Leading-edge only: the last publish of a burst that
  lands inside the window is discarded, and the fragment stays stale behind a healthy
  stream.
- **htmx's default `queue:last`.** htmx queues the trailing request on the *old* element;
  the `outerHTML` swap detaches that element, and htmx drops requests for detached
  elements. The trailing refresh is lost the same way.
- **A server-side time window per connection.** It can flush on the trailing edge, so it
  loses nothing, but it needs a background task per connection, with its own cancellation
  and error-propagation hazards, and it delays every message that arrives soon after
  another.
- **A handover whenever a swap adds fragment elements, changed set or not** (for the swap
  in flight). Catch-up from the new elements' `data-lf-at` would also cover content
  inserted without htmx, but every container refresh and every boosted navigation would
  cost a connect that runs `allowed()` and `refresh_on()` for every ref on the page.

## Consequences

- Socket traffic isn't reduced: a hot topic sends many frames. Draining the queue and
  dropping duplicate refs in the stream is the candidate if that shows up.
- Completion has to be observed on the element itself: a nested fragment whose container
  swapped while its request was in flight gets `htmx:afterRequest` only on its detached
  element, from which nothing bubbles to `document`.
- The pending refresh must start on the element the in-flight one swapped in, so the swap
  must be done when `htmx:afterRequest` fires. The wrapper pins `transition:false swap:0s`:
  with an app's view transitions or swap delay, htmx swaps after that event, the pending
  request goes to the old element, and its response lands nowhere. A refresh is never
  animated by a view transition.
- In place is not initialised: htmx attaches a swapped-in element's trigger listener
  when the swap settles, 20 ms later by default, and a trigger before then issues no
  request. The client calls `htmx.process()` on an element before it triggers it, which
  holds for any settle delay and any swap, and leaves htmx's settle effects inside a
  fragment (`htmx-added`, `htmx-settling`) as they are. Pinning `settle:0s` on the
  wrapper would remove those, and cover only swaps the refresh view answered; waiting
  for `htmx:load` would delay every trailing refresh by the settle delay.
- The early `htmx.process()` has a price: htmx's settle step initialises the element
  again and forgets the request just issued, so htmx can't abort it. The client's 30 s
  timer therefore ends the wait as a failure and aborts the request itself, without
  waiting for an `htmx:afterRequest` that a request an app cancelled or aborted never
  brings.
- The swap-in-flight rule compares two times on the browser's clock, so it needs no
  margin. It can't see a request made outside htmx: app code that inserts fragment markup
  itself calls `htmx.process()` on it and then triggers `lf:refresh` on it.
- The rule takes the response to be rendered after its request was sent, which a cached
  page is not. For a swap the refresh view didn't answer, the client therefore also
  refreshes an element whose `data-lf-at` is older than the last id, two server times. A
  render cached shortly before a publish escapes it, because ids lag the clock
  and clocks differ; and where workers' clocks differ, a fresh render is sometimes
  refreshed once more than needed.

## Evidence

- htmx 2.0.7's `issueAjaxRequest` returns early for an element no longer in the document,
  so a request queued on a swapped-out element is never sent.
- In htmx 2.0.7 the settle task removes `htmx-added` and then processes the element;
  the changed attributes make `deInitNode` run, which deletes the element's internal
  data, its `xhr` included. Seen in Chromium: after the settle, `htmx:abort` aborts
  nothing and a second trigger issues a second request. A request an app cancels in
  `htmx:beforeRequest` is opened but never sent, and `xhr.abort()` on it fires no event
  (Chromium, Firefox and WebKit).
- htmx's throttle is leading-edge only. In a prototype that used it, the last update of a
  burst was lost while every request returned 200 and every test passed: no server test
  can see a trigger that didn't fire.
- In a prototype, a 200 ms server-side window delayed consecutive messages to about 193 ms,
  against 52–63 ms for spaced ones.
