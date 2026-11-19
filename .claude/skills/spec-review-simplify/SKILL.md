---
name: spec-review-simplify
description: The wide review of docs/spec/ with the simplify focus (one home per rule, no over-specification, less text), run by parallel reviewers with fixed assignments and recorded in the local findings ledger. Phase 3 of 3 of the spec review cycle; run in a new session.
argument-hint: "[assignments to run, e.g. one-home; default: all three]"
disable-model-invocation: true
---

Run the wide review of `docs/spec/` and `docs/decisions/` with the **simplify** focus.
This is phase 3 of the cycle in [`.claude/spec-review.md`](../../spec-review.md). Read that
file first and follow it: you are the coordinator (*A wide review*), and the reviewers are
subagents you start in parallel, one per assignment below. Phase 3 starts only after the
buildable phase has ended (a `verified` or `stopped` verify pass, or a `clean` review with
nothing fixed after it); if the ledger shows none of these, say so and ask the maintainer
whether to go ahead.

Assignments given with the command: $ARGUMENTS. If any are named, start only those
reviewers and say in the round file's coverage which assignments did not run; otherwise
start all three.

**Before anything else:** if this conversation already contains a review or edits to the
spec, stop and ask the maintainer to start a new session.

A simplification never changes behaviour. If shortening a passage would change what it
prescribes, that is not a simplify finding.

## Assignments

Three reviewers, one per check, each over the whole spec.

| Assignment | Covers |
|---|---|
| `one-home` | The same rule, number, name or default stated in more than one place. List in the part file every rule that is stated more than once, with all its places; name the place that should keep it, the others link to it. |
| `over-specification` | Internals instead of behaviour: the spec describes what a user writes and observes, not how the package does it (see [`index.md`](../../../docs/spec/index.md)). Also a mechanism (a state, a timer, a special case) that exists for a case the spec could exclude or leave to the app: say what would go and what promise in `acceptance.md` would change, if any. |
| `text` | Text that can go: repetition, narrative, examples that restate the rule, table cells that hide the rule in a long sentence. Start with the hot spots the ledger shows. |

Not in this focus: contradictions (correctness), gaps (buildable). The assumption register
is not extended in this phase.

## Severity in this focus

- **blocker:** none; nothing in this focus can make the package wrong.
- **major:** a rule stated in three or more places, or in two that already differ in wording
  (they will drift); a passage so dense that an implementer would plausibly misread it.
- **minor:** a rule stated twice; internals that constrain the implementation without need.
- **nit:** text that could be shorter.
