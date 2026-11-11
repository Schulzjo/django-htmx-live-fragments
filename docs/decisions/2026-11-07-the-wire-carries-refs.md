# The server maps topics to refs, and the wire carries refs

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

When a topic is published, the browser must learn which elements to refresh. Either the
browser knows each element's topics and matches them itself, or the server knows and tells
it which elements.

## Decision

Each stream keeps a map `topic → [refs]` for its own connection, built at connect time. A
message on the bus carries a topic; the stream translates it and sends `event: refresh`
with the list of refs. Topics never reach the browser: the wrapper names its fragment and
key (`data-lf-fragment`, `data-lf-key`), never its topics, and the client has one matching
rule.
Topic hashing exists only inside the backend, to keep channel names bounded.

## Alternatives

- **Hashed topics on each wrapper, matched by the client.** It needs a hashing scheme
  shared with the browser, and it invites the mistake of treating the hash as a security
  boundary: a hash hides a topic's name, it doesn't stop anyone subscribing to it.
- **A way to address a fragment by name when publishing** (`refresh(topic, fragment=…)`).
  It reads as "refresh only this fragment", but the client can only match elements by
  fragment name, so it would refresh every instance of that fragment on every subscribed
  page. A parameter that needs a warning against its obvious reading.

## Consequences

- `refresh()` takes one argument, a topic.
- To refresh one object's fragment, publish that object's topic; a per-object topic is the
  only way to target one instance.

## Evidence

Once the stream builds the fragments at connect time, it already knows which topic belongs
to which ref, so translating on the server costs one dictionary per connection. No other
cost has been found.
