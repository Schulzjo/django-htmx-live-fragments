# An unchanged version is not swapped

Status: accepted · Supersedes: — · Superseded by: — · Revisit: apps whose `version()` leaves out what they show, or a morph swap that keeps more than an unchanged fragment

## Context

Refreshes with nothing new are normal: catch-up, `refresh-all`, a topic that covers more than
the fragment shows. Each replaced the fragment, and with it typed text, focus and widgets. The
first app to migrate fully wrote its own check, and once a refresh had failed, a cancelled swap
left the fragment marked stale for good.

## Decision

The client keeps an element whose `data-lf-version` the response repeats. It applies to every
fragment that defines `version()`, whose contract already was to change with the data. A refresh
by hand always swaps.

## Alternatives

- *A separate opt-in:* safer for an incomplete `version()`, but a second name for a contract
  that exists, and nobody depends on the old meaning before 0.1.0.
- *Comparing the HTML:* the masked CSRF token differs on every render.
- *A 304 from the server:* the refresh view would have to read the page's version, a new piece
  of client-supplied data.
- *A morph swap:* keeps more, but needs a library; it stays a possible extension.

## Consequences

- An incomplete `version()` used to cost a missed report in verify mode; now it leaves the page
  stale, and verify mode compares the same value, so it can't tell.
- The render still runs: this saves the swap, not the request.
