# Spec review: shared rules

Used by `/spec-review-correctness`, `/spec-review-buildable`, `/spec-review-simplify`,
`/spec-fix` and `/spec-verify-fix`. A review reports and never edits the spec; `/spec-fix`
edits and never reviews.

## The cycle

The spec is reviewed in three phases, always in this order:

1. **correctness**: does the spec contradict itself or the world it runs in?
2. **buildable**: can an implementer build it without guessing?
3. **simplify**: can it say the same with less?

A phase is one wide review, then fixes that are checked on their own:

1. **One wide review** (`/spec-review-<focus>`, new session): several reviewers work in
   parallel, each with a fixed assignment, and their results are merged into one round.
2. **The maintainer decides** on each new finding: fix, defer or reject.
3. **`/spec-fix`** applies the decisions.
4. **`/spec-verify-fix`** (new session) checks only what the fixes changed. If it finds a
   blocker, or a major that happens in normal use, steps 2 to 4 repeat.

The phase ends when a verify pass finds no new blocker and no new major that happens in
normal use, and at the latest after the second verify pass (see *Verdicts*); in every case,
not while a note in the ledger is undecided. There is no
second wide review of a phase.

**Why this shape** (eight single-reviewer rounds on this spec, 2026-11-14/15, 53 findings):

- A single reviewer spot-checks a different handful of outside behaviours each time, so
  every round found something new in old text, and nothing said when all had been checked.
  Fixed assignments and the assumption register replace "nothing new this time" with
  "every row checked".
- From the fourth round on, 11 of 20 findings and 3 of the 4 blockers and majors were in
  text an earlier fix had written. A fix needs its own check; the rest of the spec doesn't
  need another one.
- None of the 16 blockers and majors was a plain contradiction between two places: 10 were
  htmx or Django behaving differently than the spec assumed, 6 a sequence of events the
  protocol didn't handle. Those are found by checking and by walking sequences, not by
  reading again.

A review never changes its focus: what it notices outside its focus goes into the ledger as
a note, with its own ID and the severity `note`. The maintainer decides it like a finding,
`reject` included, and a phase doesn't end while one is undecided.

## What a review reads

`docs/spec/*.md`, `docs/decisions/*.md`, `AGENTS.md` (for conventions), the ledger and the
assumption register. The spec stands on its own: never use git history, other repositories,
earlier implementations or `.plans/` to judge it.

Sources of outside systems are kept in `.reviews/sources/` (e.g. `htmx-2.0.7.js`), so they
are fetched once and every round cites the same lines. Django, asgiref and the bus clients
are read from this repository's `.venv`.

## A wide review

The session that runs the skill is the **coordinator**. It does not review; it starts the
reviewers, merges their results and writes the round.

1. **Number and record the round.** N is the next round number in the ledger. Run
   `sh .claude/spec-state.sh save round-NN`: it records the spec as it is on disk, so the
   verify pass can later show exactly what the fixes changed.
2. **Start the reviewers in batches of at most three**, each as a subagent with a fresh
   context and the brief below, and start the next batch when one finishes. Six at once
   used up the 5-hour usage limit in under ten minutes (round 9).
3. **Each reviewer writes** `.reviews/round-NN/<assignment>.md`: what it covered, its rows
   for the assumption register, and its findings in full (the format under *A finding*,
   without IDs and without decision boxes). Its scripts and their output go to
   `.reviews/round-NN/evidence/<assignment>/`.
4. **When a reviewer stops early** (a usage limit, an API error), resume that same
   reviewer with a message once the limit has reset; never start a fresh one, which
   throws away all its work (round 9 lost a quarter of its output that way). If the model
   it ran on stays blocked, tell the maintainer and wait, or ask before switching.
5. **Merge.** Read every part file, then:
   - a reviewer whose file has no coverage list is resumed, not skipped;
   - the same problem from two reviewers becomes one finding, with the better evidence;
   - collect the support questions (below) and link each finding they settle;
   - compare each finding with the ledger (*How a new finding relates to the ledger*);
   - for each blocker and major, confirm that the quote is in the spec as quoted and that
     the evidence is named (a source line, a script that was run, a browser run). If not,
     ask that reviewer to supply it or lower the severity;
   - give IDs, add the decision boxes, write `.reviews/round-NN.md`, the ledger and the
     register.
6. **State the coverage** at the top of the round file: each assignment and what it
   covered, and the register rows still `unverified`, with the reason.

### Support questions

Some findings are not mistakes in the spec but a question of what the package supports:
which htmx versions, which browsers, HTTP/1.1 or only HTTP/2, hidden tabs, which client
library versions, which deployments. Others are a design rule the spec leaves open that
several findings hang on: what the package does when app code breaks its contract (raise,
log and skip, or fail the system check), when a long-lived part starts, stops and is
replaced. Several findings often hang on the same question (in round 9, five on the htmx
floor and the browsers; in round 11, four on app errors and four on the listener's
lifecycle), and answering it once settles them all. Ask one when two or more findings
would be fixed by the same rule.

The coordinator puts each such question at the top of the round file, before the
findings, as `Q-001`, `Q-002`, … (numbered across rounds, never reused):

- **Question:** one sentence, e.g. "Which htmx releases does the package support?"
- **Today:** what the spec says now, with a link.
- **Settles:** the findings that depend on it, and what each answer does to each.
- **Options**, as decision boxes, the recommended one marked `(recommended)`, each with
  what it costs users (who can't use the package any more, or what they see and must do)
  and what it saves (findings that go away, rows the register no longer has to check).

A finding that a question settles says so in its *At a glance* block (`Settled by Q-002
(a)`) and keeps its own boxes for the case the question is answered the other way. The
ledger lists the question like a finding, with the severity `question`.

### The brief for a reviewer

Give each reviewer: the focus and the skill's checks, its assignment word for word, the
round number, and these instructions.

- Read this file first (*What a review reads*, *The assumption register*, *Severity*,
  *A finding*, *How a new finding relates to the ledger*), then the ledger and the register.
- Read all of `docs/spec/` and `docs/decisions/`, because every part depends on the others,
  but report only what belongs to your assignment. Anything else is a one-line note, which goes into the ledger.
- Cover your assignment completely rather than stopping at the first findings: list what
  you covered (sections, register rows, sequences) so that what was not covered is visible.
- **Write as you go.** Create your part file before checking anything, and add to it after
  each checked row, sequence or finding. You may be stopped at any moment by a usage
  limit; what is in the file survives, what is only in your context doesn't.
- **Spend calls on checks, not on reading.** Every tool call re-reads your whole context,
  so put several checks into one script and one run, and print only what the check needs
  (the events seen, not the page).
- Don't edit the spec, the ledger or the register. Write your result to
  `.reviews/round-NN/<assignment>.md` and answer with the path and the count of findings
  per severity.
- Don't invent findings: "covered, nothing found" is a valid result.

## The assumption register: `.reviews/assumptions.md`

Every behaviour of an outside system that the spec relies on, one line each, with how it
was checked. Local and gitignored. Create it with this table if it does not exist:

```markdown
# Assumption register

| ID | System | Behaviour the spec relies on | Relied on in | Checked how | Result |
|---|---|---|---|---|---|
```

- **ID:** `A-001`, `A-002`, …, never reused.
- **System:** `htmx`, `django`, `sse-browser` or `bus`.
- **Behaviour:** one sentence a test could prove, e.g. "`htmx:afterRequest` fires on the
  detached source element after an `outerHTML` swap".
- **Relied on in:** the spec sections that depend on it.
- **Checked how:** the version and what was done: `htmx 2.0.7 source, line 4871`,
  `script run against Django 6.1.2 (ASGIHandler, 200 streams)`, `Chromium, Playwright`.
  Knowing it from memory is not a check.
- **Result:** `holds`, `fails: F-…` or `unverified: <why>`.

Rules for the reviewer of a system:

1. **List first.** Go through every spec and decision file and add a row for each
   behaviour of your system the spec relies on and the register doesn't have yet,
   including behaviour the spec relies on without saying so (what must be true of the
   system for this sentence to work?).
2. **Then check every row** of your system that has no result, is `unverified`, or whose
   *Relied on in* sections were changed since it was checked. Rows that hold and whose
   sections are unchanged are not checked again.
3. **Run it where it can be run.** Order and timing of events, and anything a browser or a
   server does over time, are checked by running it: htmx in a browser with Playwright
   (`tests/browser/` shows how the project drives one), Django through its ASGI handler in
   a script. Reading the source is the second choice and is named as such. Scripts and
   their output go to `.reviews/round-NN/evidence/<assignment>/` (gitignored with the
   rest of `.reviews/`), so the round file can cite them after the session is gone.
4. **Run on the edges of what is supported, not on everything.** Check each row on the
   oldest and the newest supported release (htmx, Django, the client libraries, the bus
   server) and in Chromium. Add a version in between only where the two edges differ, to
   find where it changed; add Firefox or WebKit only for behaviour the browser itself
   provides (`EventSource`, connection limits, the bfcache, timers, view transitions), not
   for what htmx does in JavaScript. Say in *Checked how* which versions and engines ran.
5. A row that fails is a finding. A row that can't be checked stays `unverified` with the
   reason; the maintainer decides whether to accept it. A row that fails only on some
   supported versions or browsers usually belongs to a support question.

## Severity

| Level | Meaning |
|---|---|
| **blocker** | Built as written, the package would lose or leak data (an update silently lost, a fragment shown to the wrong user), be insecure, or not work at all |
| **major** | An implementer has to guess behaviour a user can observe, or two places prescribe different observable behaviour |
| **minor** | Unclear or incomplete, but there is one sensible reading and an implementer would get it right |
| **nit** | Wording, formatting, style |
| **note** | Outside the review's focus; decided like a finding |

When in doubt between two levels, take the lower one. Each skill says what the levels mean
in its focus.

## A finding

A finding is written so the maintainer can decide from its first lines, and read on only
to check. One finding is one problem: cases that need different fixes are separate
findings. Its fix answers every symptom it names. Keep it under 300 words outside the evidence; a major that needs more is
probably two findings or a support question.

Each finding starts with an **At a glance** block, then a **Context** paragraph, then the
points below, then the evidence, folded.

- **At a glance:** three lines, in plain words, no htmx internals or line numbers:
  - **What goes wrong for a user:** the visible effect (a fragment stays stale until
    reload, a page stops loading, a log line appears).
  - **When:** the trigger, and how common it is, as one of: *every page*, *every
    deployment of this kind* (name it), *only when the app does X* (name it), *only on*
    a version or browser (name it), *only in tests*. Add `Settled by Q-…` when a support
    question decides it.
  - **Recommended:** the box you'd tick, and why, in one sentence.
- **Context:** two to five sentences, written for a maintainer who doesn't have this part
  of the spec in mind: what the mechanism is for and how it normally works, in plain
  words, with every term the finding uses explained. No judgement yet. Add a small
  Mermaid diagram (a sequence for an order of events, a flowchart for a cause and its
  effects) when the problem is about order, timing or who talks to whom; none when a
  sentence does it.
- **Location:** file and section, as a link with its anchor (`stream.md#limits-on-the-connect-path`).
- **Quote:** the exact text, at most three lines.
- **Problem:** what is wrong, in one to three sentences, without the evidence.
- **Consequence:** what an implementer or user would get wrong because of it. A finding
  without a consequence is a nit at most.
- **Direction:** how it could be resolved; not a rewrite.
  - **One sensible fix:** say it in a sentence.
  - **Real alternatives** (e.g. change the behaviour, or state the behaviour as it is): up
    to three options, `(a)`, `(b)`, `(c)`, each in one or two lines: what it changes, and
    what that means for users of the package and for the promises in `acceptance.md`. Say
    which one you'd choose and why, but list them all. Prefer an option that removes or
    narrows a mechanism over one that adds a state, a timer or a rule.
- **Evidence:** folded, so it doesn't stand between the maintainer and the decision:
  source lines, versions and browsers run, the scripts and their output (paths under
  `.reviews/round-NN/evidence/`), and the relation to earlier findings.

  ```markdown
  <details><summary>Evidence</summary>

  …

  </details>
  ```
- **Decision:** end every finding in the round file with boxes, unticked, for the maintainer
  to tick one of (`[x]`) and give a reason after "because" for defer or reject. One `fix`
  box when there is one sensible fix, one box per option otherwise:

  ```markdown
  **Decision:**

  - [ ] fix
  - [ ] defer, because:
  - [ ] reject, because:
  ```

  ```markdown
  **Decision:**

  - [ ] fix (a): count any successful refresh as recovery (reconnects change) (recommended)
  - [ ] fix (b): add the case to the invariant, bound 5 min + T (weaker promise)
  - [ ] defer, because:
  - [ ] reject, because:
  ```

  The ticked box is the whole decision: whether, and how. Mark the box the *At a glance*
  block recommends with `(recommended)`; it stays unticked.

Don't invent findings: a round with no new findings is a valid result.

## The ledger: `.reviews/ledger.md`

Local and gitignored. One line per finding, so it stays short enough to read at the start of
every round. Create it with these two tables if it does not exist:

```markdown
# Spec review ledger

## Rounds

| Round | Date (UTC) | Focus | New blocker | New major | New minor | New nit | Verdict |
|---|---|---|---|---|---|---|---|

## Findings

| ID | Round | Focus | Severity | Location | Title | Status | Decision |
|---|---|---|---|---|---|---|---|
```

- **Round:** wide reviews and verify passes share one numbering. In the *Rounds* table a
  verify pass has the focus `<focus> verify` (`correctness verify`).
- **ID:** `F-001`, `F-002`, …, never reused; support questions `Q-001`, … in the same
  table, with the severity `question`; notes take an `F-` ID with the severity `note`.
- **Status:** `open`, `fixed`, `deferred`, `rejected`, `duplicate of F-…`, or `settled by
  Q-…` for a finding a support question made unnecessary. A support question is `open`
  until `/spec-fix` has written its answer into the spec, then `answered`.
- **Decision:** who decided what and why, with the date: `2026-11-15 maintainer: defer, not before 0.2`;
  for `fixed`, the files changed.
- The full text of each finding (quote, problem, consequence, direction, decision boxes)
  goes into `.reviews/round-NN.md`, one file per round.

### How a new finding relates to the ledger

Before adding a finding, compare it with every ledger entry, whatever its status:

| The problem … | Then |
|---|---|
| is the same as an `open` or `deferred` entry | not new: don't report it again |
| is the same as a `rejected` entry | not new, unless you have evidence the decision missed; then add it as new and start the title with `Reopens F-…:` |
| is the same as a `fixed` entry and still there | add it as new, title starts with `Fix of F-… incomplete:` |
| was evidently introduced by the fix of an entry | add it as new, title starts with `Caused by fix of F-…:` |
| is unrelated to any entry | add it as new |

### Hot spots

After writing a round, count the findings of this focus per spec section in the earlier
rounds, whatever their status. A section with three or more is a hot spot: name it in the
report with its count, and this round's findings in it. This round's findings don't count
towards the three: `/spec-fix` fixes the findings of one section together, as one edit,
and a section seen by its first wide review has had no patch yet (round 11 would have
made nine sections hot spots at once). A hot spot is a section that keeps producing
findings after being patched, and more patches tend to produce the next round's findings;
what it needs is to be reworked as a whole, made simpler, or tried out in a prototype.
That is the maintainer's call, and `/spec-fix` asks before patching one.

**A patch is never the recommended answer** once a finding is `Fix of F-… incomplete` or
`Caused by fix of F-…` in a hot spot: the mechanism has already been patched and the patch
brought the next finding. Recommend a rework of the section, or deferring it as a known risk
for the implementation (*Verdicts*), and say which test would show the problem. The patch
stays an option. A general instruction such as "go with your recommendations" doesn't
answer this question: ask it on its own.

### Verdicts

After writing the round's findings, count its new blockers and majors. A verify pass
counts a major only if it **happens in normal use**: its *When* is every deployment, a
common configuration, or a routine event (a deploy, a bus or worker restart, a dropped
connection, a closed or hidden tab). A major whose *When* needs an unusual trigger (an
extreme size, a rare configuration, several conditions coinciding) is **rare**: it is
recorded like any finding, but it doesn't keep the phase going. The round file says, for
each major, which of the two it is and why, in one line; the maintainer can overrule it.

| Round | New blocker, or major in normal use | Verdict | Next |
|---|---|---|---|
| wide review | some | `continue` | decisions, `/spec-fix`, `/spec-verify-fix` |
| wide review | none | `clean` | if the maintainer has anything fixed: `/spec-fix`, `/spec-verify-fix`; otherwise the phase ends |
| first verify pass | some | `continue` | decisions, `/spec-fix`, `/spec-verify-fix` again |
| first verify pass | none | `verified` | the phase ends |
| second verify pass | any result | `verified` or `stopped` | the phase ends; no third pass |

**Why the stop:** in the buildable phase (rounds 11–13) every verify finding, 8 of 8, was in
text the previous fix had written, and the majors were one mechanism patched three times
(the listener's connect: F-081, F-125, F-131), the last for 100,000 topics per worker. From
there on, a test of the implementation shows more than another reading of the prose.

When the phase ends:

- every finding of this phase still `open` that is a minor, a nit or a rare major is set to
  `deferred`, decision `phase end, round N`;
- a major still `open` after the second verify pass, and the latest fix of a mechanism that
  has had findings in two passes in a row, are **known risks for the implementation**:
  status `deferred`, decision `implementation: <the required test or fault row in
  acceptance.md that will show it>`. The issue of the implementation phase that builds the
  section lists them;
- a blocker still `open` goes to the maintainer: rework the section, prototype it, or
  defer it as a known risk. Never another patch round;
- name the next phase.

A phase can't end, whatever its verdict, while a note in the ledger is undecided (the
automatic deferral below decides no note) or while a register row has no result; an `unverified` row needs the
maintainer's word that it is accepted.

Minors and nits never keep a phase going: they are fixed along the way or deferred.

## Report at the end of a round

1. The verdict on the first line: `Continue: 2 new majors (F-061, F-064).`,
   `Clean: no new blocker or major in round N.` or
   `Verified: the fixes of round N-1 brought no new blocker or major; the correctness phase ends.`
2. The support questions, if any, one line each with the findings they settle; then a
   table of the new findings: ID, severity, when (the *When* line, shortened), title.
3. Coverage: for a wide review, one line per assignment and the count of register rows that
   hold, fail and are unverified; for a verify pass, the findings checked and the size of
   the diff.
4. Hot spots, if any.
5. The notes outside this focus, each with its ledger ID.
6. The next step, from the *Verdicts* table: answer the support questions first, then
   tick a decision box under each new finding they don't settle in `.reviews/round-NN.md`,
   then run `/spec-fix`.
7. The **Next for you** block of `.claude/next-steps.md`, with the next step of item 6
   first. `/spec-fix` and `/spec-verify-fix` end their reports with it too.
