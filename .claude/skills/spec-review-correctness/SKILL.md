---
name: spec-review-correctness
description: The wide review of docs/spec/ with the correctness focus (outside behaviour, sequences of events, contradictions), run by parallel reviewers with fixed assignments and recorded in the local findings ledger and the assumption register. Phase 1 of 3 of the spec review cycle; run in a new session.
disable-model-invocation: true
---

Run the wide review of `docs/spec/` and `docs/decisions/` with the **correctness** focus.
This is phase 1 of the cycle in [`.claude/spec-review.md`](../../spec-review.md). Read that
file first and follow it: you are the coordinator (*A wide review*), and the reviewers are
subagents you start in parallel, one per assignment below.

**Before anything else:** if this conversation already contains a review or edits to the
spec, stop and ask the maintainer to start a new session. A reviewer that has just seen the
fixes is biased.

## What correctness checks

1. **Plausibility.** Behaviour the spec relies on that an outside system doesn't have, or
   has differently. Every such behaviour is a row in the assumption register and is
   checked, by running it where it can be run.
2. **Sequences.** An order of events in which the behaviour the spec prescribes breaks a
   promise the spec makes, above all the freshness invariant and the required tests in
   [`acceptance.md`](../../../docs/spec/acceptance.md).
3. **Contradictions.** Two places that prescribe different behaviour.
4. **Standalone.** Text that only makes sense with something outside the spec.

Not in this focus: behaviour the spec leaves open without breaking a promise (buildable),
duplication and length (simplify).

## Assignments

Six reviewers, started in two batches of three (*A wide review*): first `htmx`,
`sse-browser` and `bus`, which run the most checks, then `django`, `scenarios` and
`consistency`. The first four each own one system in the assumption register: list every
behaviour of that system the spec relies on, then check every row (*The assumption
register*). Once the register has rows, a system reviewer checks only the rows the rules
there name, so a later wide review costs much less than the first.

| Assignment | Covers |
|---|---|
| `htmx` | Everything the spec says or needs htmx to do, on the oldest and newest htmx release the spec supports (*Run on the edges* in the shared rules): which events fire, on which element, in which order and with which `detail`; requests, `hx-sync` and aborts; swapping, settling, initialising and cleaning up elements; attribute inheritance; history restore; view transitions; `htmx.*` API calls; the extensions the spec names. The sample code in `client.md` and `recipes.md` is part of it: follow it line by line against htmx. |
| `django` | Django 5.2 and later and asgiref: the ASGI handler and streaming responses, what each stock middleware does to a stream (compression, sessions, authentication, transactions), threads and database connections held per request, signals, templates and their context, system checks, settings, the test clients. |
| `sse-browser` | Server-sent events and `EventSource` (the wire format, reconnecting, `Last-Event-ID`, what an error means), HTTP/1.1 and HTTP/2 connection limits, buffering proxies, URL length, and what browsers do to a page over time: background tabs and timers, the back/forward cache, page visibility, the View Transitions API. |
| `bus` | Redis and Valkey pub/sub (delivery, ordering, what a subscribed connection may do, eviction, expiry, restarts), the `redis-py` and `valkey-py` asyncio clients (timeouts, reconnecting, defaults per version), and what the spec says of the in-memory backend against how one process behaves. |
| `scenarios` | Sequences of events. Take from the spec the states a fragment on the page can be in, the states a stream can be in on the client and on the server, and every event that can arrive in each (a publish, a frame, a swap, a failed or slow request, a refused, silent or closed stream, a handover, a rotation, a restart, a second event before the first is done, a page that never stops changing, many connects at once, a bus far away). Write the table of state × event with what the spec prescribes in each cell, in your part file. A cell whose prescribed behaviour breaks a promise in `acceptance.md` is a finding; a cell with two different answers is a finding; a cell with no answer is a note in the ledger, which the maintainer may defer to the buildable phase. Then walk each fault in `acceptance.md#fault-injection` and each bound of the freshness invariant through the table. |
| `consistency` | Contradictions and standalone. Compare names, numbers, defaults, limits, bounds, the order of steps, error handling and what is sent on the wire: spec files against each other, each section against the decision its **Why:** line links, the loop in `index.md` against the rest, every bound in `acceptance.md` against the delays it is the sum of. Also text that needs an earlier design, a removed feature or a document outside `docs/`, and a term a file uses but neither defines nor links. |

## Severity in this focus

- **blocker:** a contradiction, a wrong assumption or a sequence that makes the package lose
  or leak data, be insecure, or not work.
- **major:** a contradiction about observable behaviour; an assumption about an outside
  system that doesn't hold; a sequence that breaks a promise in `acceptance.md`.
- **minor:** a contradiction in naming or wording that has one obvious resolution; a
  standalone gap a reader can bridge.
- **nit:** inconsistent spelling or formatting.
