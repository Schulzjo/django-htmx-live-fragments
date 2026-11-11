# Coalescing is a client rule: one refresh in flight and one pending, per ref

Status: accepted · Supersedes: — · Superseded by: — · Revisit: the socket-traffic numbers from the capacity tests

## Context

A burst of publishes to one topic must not cause a burst of identical refreshes, and must
never lose the last one: coalescing may delay an update, it must never drop it.

## Decision

The client holds, per ref, at most one refresh in flight and one pending. A refresh
arriving while one is in flight marks the ref dirty; when the in-flight one completes, the
ref is refreshed once more. The state is keyed by the ref string, which survives the swap.
The server sends every message.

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
- Completion has to be observed on the element itself, because events from a detached
  element don't bubble to `document`.
- The swap-in-flight rule compares two times on the browser's clock, so it needs no
  margin. It can't see a request made outside htmx: app code that inserts fragment markup
  itself triggers `lf:refresh` on it.

## Evidence

- htmx 2.0.7's `issueAjaxRequest` returns early for an element no longer in the document,
  so a request queued on a swapped-out element is never sent.
- htmx's throttle is leading-edge only. In a prototype that used it, the last update of a
  burst was lost while every request returned 200 and every test passed: no server test
  can see a trigger that didn't fire.
- In a prototype, a 200 ms server-side window delayed consecutive messages to about 193 ms,
  against 52–63 ms for spaced ones.
