# Subscribe on connect, from the refs on the page

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

A browser must be subscribed to exactly the topics of the fragments it shows, and only to
those its user may see. The topics depend on the request (`self.request.user`) and the key,
so the server has to resolve them; the question is when, and what the browser presents to
get them.

## Decision

The subscription is decided when the stream connects. The page's wrappers carry only
`data-lf-fragment` and `data-lf-key`; the client sends those refs as `?f=`, and the stream
view builds each fragment with the real request and key, skips it unless `allowed()`, and
subscribes to the union of `refresh_on()`. This is the refresh view's trust model applied
one request earlier.

Streams rotate every `STREAM_MAX_AGE`, randomised ±20%, so that the subscription expires.
The connect is the only moment `allowed()` and `refresh_on()` run for it; without
rotation, a user whose access was revoked would stay subscribed for as long as the tab
stays open. The randomisation keeps streams opened together, after a deploy for example, from rotating
together. The client opens the new stream before closing the old one, so no publish falls
between them.

## Alternatives

- **Resolve topics at render time and sign them into a token** the client presents when it
  connects. The script tag that would carry the token renders in `<head>`, before the
  body's fragments, so the token can't be built from the page; it has to cover every
  fragment the user could see. Enumerating fragments that way has no keys, so keyed
  fragments need a second, class-level way to list their topics, which must do its own
  scoping because `allowed()` can't run without an instance. The token expires, so the
  client needs to detect a refused stream, and EventSource reports a refusal exactly like
  navigating away. Each cost follows from the one before; all of them follow from resolving
  topics before the page is complete.
- **Put topics in the DOM and let the client subscribe to them.** A client could subscribe
  to anything it can name.

## Consequences

- `allowed()` and `refresh_on()` run once per fragment per connection, in a thread. The
  ref cap (200) bounds that work per connection.
- Revocation of a subscription waits for the next rotation (`STREAM_MAX_AGE`); content is
  re-authorised on every refresh regardless.
- A fragment added to the page later needs the stream to change its subscription: the
  client's fragment-set handover.
- A fragment's topics must stay the same for one user and key while a page shows it, a
  rule the package can't check. A topic `refresh_on()` starts to list later is subscribed
  at the next connect, but what it received in between reaches no stream, and that
  connect's `since` is later than all of it. What varies goes into the key, so a change
  re-renders the fragment as a new element, which the handover subscribes and catches up
  from its render.
- A keyed fragment needs no extra declaration: the page already says which keys exist.

## Evidence

In a prototype of this design, a two-user chat updated 5 out of 5 times, and a forged `?f=`
naming another user's private room received nothing. Its latency, 52–63 ms Alice→Bob, was
measured with an in-memory backend in one process, so it says nothing about the bus hop or
the cross-process path; that is a release criterion, measured with the pub/sub backend
across two processes.
