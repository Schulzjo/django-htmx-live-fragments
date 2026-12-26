# A ref skipped at connect is refreshed once, so its fragment can leave the page

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

The stream skips a ref whose name is unknown, whose key is malformed, or whose
`allowed()` is false. The page still shows that fragment as it was rendered, and nothing
refreshes a ref that isn't subscribed:

- An object deleted between the page's render and its stream's connect leaves its
  fragment on the page, showing deleted data until the user reloads.
- A user whose access is revoked keeps the content after the next rotation, because the
  new stream skips the ref, so no publish can reach it, so the refresh that would have
  removed it never comes.
- Verify mode can't report either: its check ends on a 403.

Each is a fragment that renders and is never refreshed again, behind a stream that looks
healthy.

## Decision

The stream lists every ref it skipped in its catch-up `refresh` frame, next to the refs
published since `since`, or covers them with the `refresh-all` that replaces that frame
when catch-up is impossible. The client refreshes them like any other ref; the refresh view
answers 403 or 404, and the client's ordinary gone path removes the fragment (or, if
`lf:gone` is cancelled, marks it `data-lf-gone` and stops subscribing to it).

The stream decides nothing about content: removal goes through the refresh view, so there
is still one authorisation path.

The stream also names the skipped refs in `event: warning`, as `skipped_refs`. If the
refresh of one gets a 200, because `allowed()` turned true between the connect and the
fetch, the client runs a handover to subscribe it, after a random 1–10 s that doubles for
each consecutive stream on which this happens, up to 5 minutes. The swapped-in element
counts as new, so the new stream catches up from the moment that refresh was fetched.

## Alternatives

- **Skip silently.** The fragment stays on the page and is never refreshed: the failure
  the ref cap already refuses to allow when it drops refs, there by refusing loudly.
- **A new `event: gone` naming the skipped refs**, removed without a fetch. It saves one
  request per skipped ref, but adds a frame type, and makes the stream a second place that
  decides a fragment is gone, which disagrees with the refresh view whenever `allowed()`
  changes between the two.
- **Refuse the whole connect when any ref is skipped.** One stale or forged ref would deny
  every fragment on the page its updates.
- **Leave a skipped ref that comes back unsubscribed until the next connect.** No new key
  on the wire, but the fragment is on the page and deaf until a rotation, up to
  `STREAM_MAX_AGE` away. A publish in that time is never caught up, because a skipped ref
  is outside what the stream's ids claim, and verify mode reports the fragment.
- **Subscribe it at once, without a delay.** A fragment whose `allowed()` answers the
  stream and the refresh view differently would then reconnect its page in a loop.

## Consequences

- Revocation has a bound for content as well as for the subscription: content goes at the
  next refresh, and at the latest at the next rotation.
- After a deploy that removes or renames a fragment, open pages drop it at their next
  connect, with a 404.
- A forged `?f=` gets a refresh frame naming refs it sent itself; fetching them yields the
  403 or 404 the refresh view gives anyone, so nothing new is learned.
- One extra request per skipped ref per connect. A healthy page skips none, so a connect
  on a page whose data didn't change still issues zero refreshes.
- A ref skipped at connect whose `allowed()` is true again by the time the client fetches
  it swaps in normally, and is subscribed by a handover, which also catches up any
  publish in between: within 10 s the first time, and later, up to 5 minutes, while
  skipped refs keep coming back on consecutive streams.
- The warning frame carries a third key. It names only refs the browser sent, so it tells
  a forged request nothing the refresh view doesn't already answer.
- A fragment whose `allowed()` is false for the stream and true for the refresh view costs
  its page one connect per retry, slowing to one every 5 minutes.

## Evidence

The refresh view answers 403 exactly when `allowed()` is false, and 404 for an unknown
name or a malformed key, and the client removes a fragment on either, so this needs no
event, attribute or concept of its own. Without it, revocation has no bound for content: a
revoked user's fragment is skipped at the next connect, so it can never receive the
refresh that would remove it.
