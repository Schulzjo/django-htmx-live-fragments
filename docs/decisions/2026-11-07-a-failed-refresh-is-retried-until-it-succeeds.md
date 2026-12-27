# A failed refresh is retried with backoff until it succeeds

Status: accepted · Supersedes: — · Superseded by: — · Revisit: the outage scenarios' convergence times from the capacity tests

## Context

A refresh can fail: a 5xx, an unmarked or unexpected response, a network error, a
timeout. There is nothing to swap in, and nothing says the fragment is gone, so the client
keeps the old content and marks it `data-lf-stale`. Once the system recovers,
only the client can bring that fragment current: its topic may never be published again,
the stream is healthy throughout, so no `refresh-all` comes, and verify mode doesn't check
a stale-marked fragment. Left alone, the package's one promise, that every fragment on a
visible page is current within T once the system is healthy, breaks with no sign but the
mark. Whatever repairs it runs in every tab that shows the fragment, so it must not turn an
outage into load.

## Decision

The client retries a failed ref until a refresh succeeds or finds it gone: after a random
3–6 s, doubled for each consecutive failure of that ref, up to **60 s**. A retry is an
ordinary refresh of the ref, so the one-in-flight-one-pending rule applies. Any refresh of
the ref that succeeds, retried or published, clears the count and the mark. A ref whose
elements have all left the page stops retrying.

## Alternatives

- **Retry once.** Bounded load, but a fragment that fails twice stays stale indefinitely
  after recovery.
- **Retry when the stream next reconnects or rotates.** No timers, but a database outage
  leaves the stream healthy, so the retry waits for the next rotation: minutes, not
  seconds.
- **Retry at a fixed interval.** Simple, but during an outage every tab hits the failing
  view at the same rate for as long as it lasts.
- **A longer cap (5 minutes).** Less load from a fragment that is permanently broken, but
  a fragment that failed through a long outage would take up to 5 minutes to recover.

## Consequences

- Every fragment that failed during an outage is current within 60 s of recovery, plus
  T; the freshness invariant states that bound.
- A fragment whose refresh always fails costs each tab one request a minute, and shows
  `data-lf-stale` for as long as it fails.
- The randomised delays spread the retries after an outage, as the `refresh-all` spread
  does after a bus outage.
- A ref that raised at connect and whose first fetch failed too is repaired by these
  retries: the first one that succeeds after recovery shows the current state and starts
  the handover that subscribes it again.

## Evidence

Following a database restart through the client: the stream stays open, so no reconnect
and no `refresh-all` come; every refresh during the restart gets a 500, and any fixed
number of retries can land inside the restart. Only retrying until a refresh succeeds
brings the page back without a publish.
