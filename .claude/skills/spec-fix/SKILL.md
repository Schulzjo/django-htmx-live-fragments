---
name: spec-fix
description: Apply the maintainer's decisions on spec review findings from the local ledger - fix, defer or reject - with small, scoped spec edits. The fix step of the spec review cycle.
argument-hint: "F-012 F-013, defer F-014, reject F-015: <reason>"
disable-model-invocation: true
---

Apply the maintainer's decisions on findings in `.reviews/ledger.md`, following the cycle in
[`.claude/spec-review.md`](../../spec-review.md). Read that file first.

Decisions given with the command: $ARGUMENTS

**Where the decisions come from:**

- **Given with the command** (`F-012 F-013, defer F-014, reject F-015: <reason>`): use those;
  they win over the boxes.
- **Otherwise, the ticked boxes:** under each finding in `.reviews/round-*.md` whose ledger
  status is `open`, the box marked `[x]` is the decision (`fix`, `fix (a)`/`(b)`/`(c)`,
  `defer` or `reject`), and the text after "because" is the reason ("no reason given" if
  empty). A ticked option is the way to fix it: implement that option, as described in the
  finding's *Direction*, and no other. Boxes of findings that are
  no longer `open` are history; ignore them.
- **More than one box ticked for a finding:** ask, don't guess.
- **Nothing given and nothing ticked:** list the `open` findings (ID, severity, location,
  title) and ask the maintainer to tick boxes or name decisions.

Never decide for the maintainer.

## Steps

1. **Read** the ledger and, for each finding named, its full text in `.reviews/round-NN.md`.
2. **Record defer and reject** first: set the status and write the reason and the date into
   the *Decision* column (`2026-11-15 maintainer: reject, <reason>`).
3. **Apply answered support questions next** (`Q-…`, the ticked option at the top of the
   round file). A support question is answered where the spec states what it supports,
   usually a decision file (e.g. the htmx floor) and the sections that name versions or
   browsers; its tick approves the change in supported versions it names. Then, for each
   finding it settles: if the answer makes the finding moot, set it to `settled by Q-…`;
   if not, the finding's own box decides as usual. Rows of the assumption register that
   only concerned versions or browsers no longer supported are marked `out of scope:
   Q-…`. Set the question to `answered`, *Decision* `<date> maintainer: (a) <answer>;
   changed <files>`. A question counts as one of the five groups below.
4. **Group the findings by the section they change, and fix at most five groups in one
   call**, blockers first, then majors. Findings that touch the same section are fixed
   together, as one edit that resolves them all, not as patches on top of each other. If
   more were chosen, list the rest as still to do: their boxes stay ticked, so the next
   `/spec-fix` takes them.
5. **Ask before patching a hot spot.** If the ledger has three or more findings of this
   focus in the section a fix would change from rounds before the finding's own (whatever
   their status; *Hot spots* in the shared rules), and the fix is more than a correction
   of wording, don't make it: leave the finding
   `open` with *Decision* `needs decision: hot spot, <count> findings in <section>`, untick
   its box, and say in the report what a rework of the section or a prototype would settle
   that another patch would not. A tick on a finding whose *Decision* says so approves the
   patch. If the finding is `Fix of F-… incomplete` or `Caused by fix of F-…`, don't
   recommend the patch (*Hot spots* in the shared rules): recommend the rework or deferring
   it as a known risk for the implementation, and ask even if the maintainer said to follow
   your recommendations.
6. **For each fix, the smallest edit that resolves the finding:**
   - **Replace, don't add.** A fix rewrites the sentence that is wrong. If it needs more
     than a few added lines, look for what the new text makes unnecessary and remove it in
     the same edit. Every sentence a fix adds is new text nobody has reviewed.
   - **Nothing a user would notice, and no weaker promise, without the maintainer.** Don't
     make the fix if it needs any of these, unless the ticked option names it (then the
     tick is the approval):
     - a new state, timer, setting, system check, public name, wire frame or dependency;
     - behaviour a user of the package would notice, even if nothing new is added (e.g. a
       refresh no longer animated by view transitions, a newer htmx API required);
     - a weaker or narrower promise in `acceptance.md`: a longer bound, a new exception, a
       target measured under easier conditions, a renamed or dropped required test.

     Instead, describe the proposal in the report (what changes for users or for the
     release criteria, and the alternative) and leave the finding `open` with *Decision*
     `needs decision: <one line>`. Untick its box in the round file, so the maintainer
     decides again. A tick on a plain `fix` approves fixing the finding, not every way of
     fixing it; a tick on `fix` for a finding whose *Decision* says `needs decision: …`
     approves exactly the proposal written there. The same applies when the ticked option
     turns out to need more than it says: ask, don't stretch it.
   - **One home per rule.** Before changing a rule, a number, a name or a default, search
     `docs/` for every place that states it (search for the concept, not only the old
     wording). Change it where it lives; elsewhere replace the restatement with a link
     rather than editing a copy.
   - **Decisions:** until 0.1.0 a decision file is edited in place, and every spec section it
     shapes keeps its `**Why:**` line (`AGENTS.md`, "How a change is made").
   - **Outside behaviour.** If the new text relies on something htmx, Django, the browser
     or the bus does, check it before writing it (run it where it can be run), and add or
     update its row in `.reviews/assumptions.md`. A row whose *Relied on in* section you
     changed gets that section's new name; a row the fix made untrue is corrected.
   - **The neighbours and the other end.** Before closing a finding, look for the same gap in
     the neighbouring methods, settings and checks, and at the other end of the contract.
     Close a finding with two symptoms only when both are answered.
   - **Write the spec as if the behaviour already exists.** No history, no "changed from",
     no reference to the review.
7. **Check:** `uv run ruff format .` (it formats Python blocks in Markdown) and `uv run
   pytest` (the server tests, including the decision log and the spec markers). Fix what
   they report.
8. **Update the ledger:** status `fixed`, *Decision* `<date> maintainer: fix; changed
   <files>`.

Don't commit. Don't review: noticing a new problem while fixing is not a finding for the
ledger; mention it in the report in one line.

## Report

- Per finding: ID, what changed, in which files, and whether the fix added behaviour (a
  state, a timer, a rule) or only corrected text.
- Proposals that need a decision, each in two or three sentences.
- The size of the change: lines added and removed in `docs/`
  (`sh .claude/spec-state.sh diff round-NN --shortstat`, NN being the last round in the
  ledger).
- The check results.
- Next step: once no ticked finding is left to fix, `/spec-verify-fix` **in a new
  session**. It checks what these fixes changed; the spec is not reviewed as a whole
  again in this phase.
