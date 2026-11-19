# A connect catches up on what changed; it doesn't refresh everything

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

Between a page's render and its stream's subscription there is a gap, and a publish in that
gap would be missed. The same gap opens on every reconnect.

## Decision

The bus keeps one expiring key per topic with its last-published time
(`LAST_PUBLISHED_TTL`, 1 h). Every connect sends `since`, the oldest moment the client can't
vouch for: for elements no stream has covered yet, their smallest `data-lf-at`, the time
their page's request started, or the last id it received if that is older and covered
elements remain on the page; otherwise the last id, which EventSource's own retries send
as `Last-Event-ID`. An element is covered once a stream whose URL was built while it was
on the page has opened, and a wrapper a refresh swaps in takes the standing of the one it
replaced: after a refused handover, the reopen still resumes from the elements that
handover was for, while a page whose fragments have all refreshed still rotates from the
last id. The stream subscribes first, then reads the last-published times, and refreshes
only the refs whose topics were published after `since` minus `CATCH_UP_MARGIN` (5 s).
Anything uncertain (a listener reconnect, a `since` older than the TTL, or older than the
last bus gap once `CATCH_UP_MARGIN` is subtracted, a queue overflow) falls back to
`refresh-all`. A listener that reconnects records the gap on the bus, so a stream
that ended during the outage gets `refresh-all` on whichever worker it reconnects to.

The margin is `PUBLISH_TIMEOUT` (2 s) plus 3 s for the hosts' clocks. A publish is stamped
by its publisher before it is sent, so a slow send makes the stamp older than the moment
the bus handled it, by up to the timeout.

The bus also holds a marker with no expiry. Every listener checks it when it connects; if
it is absent, the bus has lost its data, and the listener records a gap and then sets the
marker. `MemoryBackend` loses its times with its process, so it reports its own creation,
less `CATCH_UP_MARGIN`, as the last gap: one process has no clock skew or slow send to
allow for.

## Alternatives

- **A margin of 2 s, for the clocks alone.** It leaves nothing for the send: a publish
  held for most of `PUBLISH_TIMEOUT`, from a host whose clock runs slightly behind, is
  stamped before an id the stream already sent, and a stream that resumes from that id
  never catches it up.
- **Let the bus stamp the time**, in a script around `SET` and `PUBLISH`. It removes the
  publisher's clock and the send from the comparison, but adds scripting to the backend
  and leaves ids and `data-lf-at` on the workers' clocks.
- **Record a gap whenever a listener starts**, instead of keeping a marker. Every rolling
  deploy would then send `refresh-all` to each tab that reconnects.
- **Require a bus with persistence.** A requirement the package can't check, and
  persistence can still lose the last second of writes.

- **Refresh every fragment on every connect.** Correct and simple, but on a page of 50
  seeded cards it is 50 re-fetches on every page load to cover a gap of a few hundred
  milliseconds, and the same burst after every deploy.
- **An event log with replay.** Exact, but a log, a cursor and compaction, for a system
  whose refreshes re-read current state anyway.

## Consequences

- One extra `SET` per publish, and per connect one read of the topics' last-published
  times and the last bus gap.
- Hosts' clocks must agree within 3 s (NTP). An extra refresh is harmless; a missed one is
  not, so the margin errs towards refreshing: a connect also refreshes the refs whose
  topics were published in the 5 s before `since`.
- A publish made while the bus was unreachable recorded no time either, so a listener
  reconnect still sends `refresh-all`.
- A bus that restarts without its data costs one `refresh-all` per tab that resumes, even
  when no listener was connected to see it go; so does a project's first connect ever.
  One more read per listener connect.
- Users see no new concepts.

## Evidence

This is not an event log: nothing is replayed, keys expire, and anything uncertain falls
back to `refresh-all`. The catch-up order (subscribe, then read) means every publish is
either visible to the read or delivered live, because the publisher writes the time before
it publishes. On a page whose data didn't change since it rendered, a connect issues zero
refreshes.
