---
name: spec-review-buildable
description: The wide review of docs/spec/ with the buildable focus (could an implementer build it without guessing?), run by parallel reviewers with fixed assignments and recorded in the local findings ledger. Phase 2 of 3 of the spec review cycle; run in a new session.
disable-model-invocation: true
---

Run the wide review of `docs/spec/` and `docs/decisions/` with the **buildable** focus.
This is phase 2 of the cycle in [`.claude/spec-review.md`](../../spec-review.md). Read that
file first and follow it: you are the coordinator (*A wide review*), and the reviewers are
subagents you start in parallel, one per assignment below. Phase 2 starts only after the
correctness phase has ended (a `verified` or `stopped` verify pass, or a `clean` review with
nothing fixed after it); if the ledger shows none of these, say so and ask the maintainer
whether to go ahead.

**Before anything else:** if this conversation already contains a review or edits to the
spec, stop and ask the maintainer to start a new session.

Each reviewer reads the spec as the person who has to implement its part, with nothing but
the spec and the decisions.

## What buildable checks

1. **Guesses.** Behaviour the spec leaves open where an implementer must choose: error
   paths, empty and concurrent cases, reconnects, timeouts, ordering, what happens on the
   second call.
2. **Interfaces.** Public names, signatures, types, return values, exceptions, settings and
   their types and defaults, system checks, wire frames: each one fully stated where it is
   defined.
3. **Testable rules.** A rule with no observable outcome, so no test could prove it; a rule
   that [`acceptance.md`](../../../docs/spec/acceptance.md) requires but that the spec never
   states.
4. **Wrong use and silent failures.** What each public method, setting and tag does when the
   user gets it wrong (`async def`, a wrong type, a forgotten `return`, the same thing
   twice); each "must" without an "otherwise"; each debounce without a longest wait; each
   failure the spec leaves silent.

Not in this focus: contradictions and wrong assumptions (correctness), duplication and length
(simplify). The assumption register is not extended in this phase.

## Assignments

Five reviewers, one per part an implementer would build. Each applies all three checks to
its part and lists, in its part file, every public name, setting, frame and rule it went
through.

| Assignment | Covers |
|---|---|
| `client` | `client.md` and the client side of `recipes.md`: could the script be written from this text alone? For every state and event in it (use the table of the correctness phase's `scenarios` reviewer if a round folder has one): is the behaviour stated? |
| `stream-wire` | `stream.md` and `wire-format.md`: the stream view, its lifecycle and limits, every frame and field. |
| `server-api` | `fragments.md`, `publishing.md`, `security.md`, `settings.md` and what `index.md` shows the user writing: classes, template tags, views, signatures, settings, system checks. |
| `backends` | `backends.md`: the backend interface and both backends, including start, stop, failure and reconnect. |
| `acceptance` | `acceptance.md` against all the rest: for every required test, fault and bound, is the rule it tests stated in the spec, and could the test be written from the text? For every rule in the other files with observable behaviour, is there a way to test it? |

## Severity in this focus

- **blocker:** a gap where every plausible guess leads to lost or leaked data or a package
  that doesn't work.
- **major:** a gap about observable behaviour where reasonable implementers would choose
  differently.
- **minor:** a gap with one obvious answer; an interface detail an implementer can infer.
- **nit:** a missing cross-link, an example that would help.
