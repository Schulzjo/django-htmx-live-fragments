---
name: spec-verify-fix
description: Check what the last /spec-fix calls changed in docs/spec/ - is each finding resolved, and did the new text bring a new problem - without reviewing the rest of the spec. The step after /spec-fix in the spec review cycle; run in a new session.
argument-hint: "[base: a round name such as round-09, or a commit; default: the previous round]"
disable-model-invocation: true
---

Check the fixes made since the last round, following the cycle in
[`.claude/spec-review.md`](../../spec-review.md). Read that file first: the severity scale,
the format of a finding, the ledger, the assumption register, the verdicts, the report.

Base given with the command: $ARGUMENTS

**Before anything else:** if this conversation already contains a review or edits to the
spec, stop and ask the maintainer to start a new session. Whoever wrote a fix reads it as
it was meant.

This pass looks at the changed text and at what depends on it. It is not a review of the
spec: text no fix touched was covered by the wide review and is not read for new problems.

## Steps

1. **Find the change.** N is the next round number in the ledger; the base is the one
   given with the command, otherwise `round-<N-1>`.
   - `sh .claude/spec-state.sh diff <base>` shows what changed on disk since then. If the
     base doesn't exist, say so and ask for one (any commit works). If the diff is empty,
     say so and stop.
   - Then `sh .claude/spec-state.sh save round-NN`, so the next pass starts from here.
2. **Find the findings the change belongs to:** the ledger entries set to `fixed` since the
   base round, with their full text and the ticked option in `.reviews/round-*.md`. The
   focus of this pass is theirs.
3. **Per fixed finding:**
   - **Resolved?** Read the section as it is now. The problem the finding names must be
     gone, not reworded, moved or covered by a new exception.
   - **As decided?** The fix is the ticked option and no other, and nothing a user would
     notice was added beyond it.
4. **Per changed passage** (every hunk of the diff):
   - **Whose is it?** A hunk that belongs to no fixed finding is reported as such.
   - **Outside behaviour.** Every added or changed sentence that relies on htmx, Django,
     the browser or the bus has a row in the assumption register, checked now, by running
     it where it can be run. Rows whose *Relied on in* section changed are checked again.
   - **Sequences.** For every rule, state, timer, number or default the hunk adds or
     changes: name the states and events it takes part in, and walk them. What happens
     when the event arrives twice, late, during a request, during a swap, on a stream
     that is refused, silent or being handed over? Does every promise in `acceptance.md`
     that touches it still hold, with the same bound?
   - **Other places.** Search `docs/` for every other statement of the changed rule,
     number, name or default (the concept, not only the wording). They agree with the new
     text or link to it.
   - **Decisions.** The decision files and `**Why:**` lines that shape the changed section
     still say what the section says.
5. **Record what you find** as a round of its own:
   - a problem a fix left behind: title starts with `Fix of F-… incomplete:`;
   - a problem the new text brought: title starts with `Caused by fix of F-…:`;
   - a problem in text no fix touched is a one-line note in the ledger, unless it would be a blocker or
     major: then it is a finding, and the report says that it lies outside the fixes.

   Write `.reviews/round-NN.md` (the base, the size of the diff, the findings checked, then
   the new findings in the format of the shared rules, *At a glance* block first, evidence
   folded), add the round to the ledger with the focus `<focus> verify`, and update the
   register. Scripts and their output go to `.reviews/round-NN/evidence/`; checks run on
   the edges of what is supported, as for a wide review.
6. **Verdict and report,** as in the shared rules (*Verdicts*): say for each new major
   whether it happens in normal use or is rare, and why, in one line. On the first verify
   pass of the phase: `continue` if it found a blocker or a major in normal use, otherwise
   `verified`. On the second: the phase ends either way, once every note is decided (`verified`, or `stopped` with the
   known risks for the implementation listed); there is no third pass.

Don't edit the spec. Don't invent findings: fixes that hold are the expected result.
