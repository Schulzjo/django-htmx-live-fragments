# The vocabulary is "refresh"

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

Every user-facing term should be definable in one sentence that uses no other package term.
At each call site a name should say who is speaking, when, and what will visibly happen.

## Decision

- `refresh_on()` on the fragment and `refresh()` at the write: the same verb at both call
  sites, spoken from the UI's point of view, as an instruction. The string passed to
  `refresh()` refreshes every fragment whose `refresh_on()` lists it.
- `data-lf-*` is the package's only attribute prefix, next to htmx's own `hx-*`.
- `lf:refresh` is the trigger the wrapper listens for; `lf:gone` is the event it emits.
- `{% live_fragments_js %}` loads the client.
- `key` means only the per-instance key, never the registry name.
- "Topic" is a word in the docs, never a name in the API.
- Handle, token, transport, wrapper, coalesce and catch-up are internal terms and stay out
  of user docs. `backend` is the one infrastructure word users see.

## Alternatives

- `topics()` / `publish()`: describe the publish/subscribe mechanism, not the outcome.
- `tags()` / `invalidate()`: require thinking in cache terms.
- `changed()`: past tense, and at the call site inside a transaction nothing has changed
  yet.
- `depends_on()`: doesn't say what depends on what.
- `notify()`: collides with user notifications.
- `{% live_fragments_script %}`: one letter away from `{% live_fragment %}`.
- One word for the mechanism and another for the event (`invalidate` in the API,
  `lf:refresh` in the browser): two words for one thing.

## Consequences

One verb across the API and the client events, which makes the link between a write and the
fragments it refreshes self-evident.

## Evidence

The chosen pair passes the one-sentence test: "`refresh_on()` lists the topics a fragment
refreshes on; `refresh(topic)` refreshes every fragment that lists it." Each rejected pair
needs a second idea to explain it, publish/subscribe or cache invalidation, before a reader
knows what will visibly happen.
