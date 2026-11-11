# No push mode: the stream carries no HTML

Status: accepted · Supersedes: — · Superseded by: — · Revisit: the fan-out numbers from the capacity tests

## Context

Instead of telling browsers to re-fetch, the server could render a fragment once and push
the HTML to every subscriber. That saves one round trip, and for content identical for every
viewer it turns N renders into 1.

## Decision

The package ships invalidation only: no HTML travels on the realtime channel.

- **One render path is one authorisation path.** In invalidation mode a fragment's HTML is
  produced only by an ordinary Django view, so every update runs the same permission checks
  as the first page load. Push adds a second path, in the publisher, where nothing
  re-authorises: a user whose access was revoked still receives the next pushed update.
- **Making push safe is fragile.** Pushed content must be rendered without a request, and
  first paint must render exactly as a push does, so every caller of the render function
  would have to know push exists.
- **The payoff is small or unproven.** Push saves one round trip (52–63 ms). It turns N
  renders into 1 only for content identical for every viewer, and most fragments are
  per-user.

If push is added, it comes as a separate kind of fragment whose content method has no
`self` and no `request`, so there is nothing per-user to misuse.

## Alternatives

- **Push as an opt-in kind of fragment, sharing `LiveFragment`'s instance methods.** Pushed
  content is rendered once, in the publisher, and delivered to every subscriber, so nothing
  re-authorises it, and anything the content reads from the request leaks to everyone. An
  instance-based API makes that easy to get wrong in three ways: a `request = None`
  sentinel fails as `'NoneType' object has no attribute 'user'`, which reads as an ordinary
  bug and invites the fix that reinstates the leak; guarding against it means an instance
  with no `request` attribute at all; and first paint must render exactly as a push does,
  or a fragment that reads the user works on its own page and leaks on its first publish.
- **Push rendered with the publisher's request, or a fabricated one.** Delivers one user's
  content to everyone.

## Consequences

- Every update costs one HTTP round trip per viewer.
- One write to a topic with N viewers causes N renders. That multiplication, not the number
  of open connections, is what a deployment must be sized for; rendering once and pushing
  the result (broadcast) is the only library-level change that removes it.

## Evidence

The round trip is small: a prototype measured the whole invalidation loop at 52–63 ms in
one process. Push mode was the most fragile code in that prototype: it needed an instance
with no `request` attribute, a `__getattr__` guard and a first-paint rule. A guard that
applied only on the publish path passed every test while first paint used the real
request; the leak was found by reading the code, not by a test. The load argument is
unmeasured; the capacity tests' fan-out scenario decides it.
