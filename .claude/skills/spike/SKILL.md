---
name: spike
description: Run one spike of phase 0 end to end - the experiment on its never-merged spike/ branch, in a worktree of its own, the measurement behind each answer checked once, and a note for the maintainer's review. Run in a new session per spike.
argument-hint: "[branch from the spikes issue, e.g. spike/client-refresh-htmx; default: the first unticked spike]"
disable-model-invocation: true
---

Run the spike `$ARGUMENTS` (with none given, the first unticked one in
`.plans/phase-0-spikes.md`; say which). Read AGENTS.md first: its non-negotiables say what
the package may do, and the spike measures whether the spec's design holds; it doesn't
build the package.

**Before anything else:** if this conversation already contains another spike or a PR,
stop and ask the maintainer to start a new session. One spike, one session, one branch.

A spike answers its question and is never merged. It writes no package code that a later
PR keeps, and posts nothing. What it teaches goes into its note; a spec change it shows is
proposed there, and nothing under `docs/` changes before the maintainer decides.

## 1. Read the question

1. **The spike's block** in `.plans/phase-0-spikes.md`: the question, how, the result that
   would change the spec, the time box, the seeds. If no block names this branch, stop and
   say so. If the issue (`Issue:` line) shows its box ticked, stop: it is answered.
2. **Read in full:** the spec sections the block links, the assumptions it names in
   `.reviews/assumptions.md`, and the seed scripts. The seeds already checked parts of the
   question: start from them, and say where the spike goes beyond them.
3. **What exists now:** the merged code on `initial-implementation`. Where the block's
   *How* plans a stub for something that is merged (a stub server for the wrapper, a fake
   refresh view), use the real one: the test project, `render_fragment`, the refresh view.

## 2. The worktree

The spike runs in its own worktree, so the main checkout stays free for `/impl-pr`:

```bash
git fetch && git worktree add .plans/worktrees/<slug> -b spike/<slug> origin/initial-implementation
cd .plans/worktrees/<slug> && uv sync
```

`.plans/` is gitignored, and ruff, mypy and pytest in the main checkout don't look inside
it. Every file of the spike is written in the worktree, and every command runs there. A
spike that needs the bus servers uses `docker compose up -d --wait` from the main checkout:
while it loads them, no other session runs the bus tier.

## 3. The experiment

Write the smallest thing that answers the question as the block asks it: every version,
engine and server the block names, each measured, none assumed from another. Scripts go in
`spike/` in the worktree; each prints what it measured, and one command reruns them all.
A number is measured, never estimated; a run that flakes is run again and reported with
its spread.

Stop and ask, with what you have so far, if:

- answering needs more than the block's *How*: another method, a version, engine or
  server it doesn't name;
- the answer would need building what a later phase builds (the real client, the listener).

Commit the spike's files on `spike/<slug>` as you go: running `/spike` is the maintainer's
request for that. Never push it, and never open a PR for it.

## 4. One check of the measurements

Start **one `reviewer` subagent** with a fresh context. Give it the draft note, the
scripts and the block. Ask it whether each script measures what the note says it does, on
the versions and engines named, and to rerun the measurement behind each answer. It
reports findings of two kinds only: a claim the scripts don't support, and a part of the
question left unanswered. Fix each one: rerun, or narrow the claim to what was measured.
There is no second pass; what is left goes into the note as a limit of the answer.

## 5. The note, then stop

Write `.plans/spike-<slug>.md` in the main checkout, at most about two screens:

- **Question:** the block's, in one or two sentences.
- **Answer:** first a plain yes, no, or the limit found, then why, in a short paragraph.
- **Measured:** what ran, on which versions, engines and servers, with the numbers in a
  table, and the commit of `spike/<slug>` that reruns them (the one command).
- **Spec:** "no spec change", or the edit the answer calls for, quoted where the spec
  would change, with the decision it needs. The spike makes no edit.
- **Questions for the maintainer:** each as AGENTS.md's *Conventions* say a question is,
  numbered: a sentence ending in "?" ("Should client.md's sentence '…' be corrected to
  '…'?"), then the options, the recommended one first, each saying what follows (a
  `docs/` PR, a decision file, a note for a later phase). Accepting the note is always
  the first question.
- **For the implementation:** what a later PR should know (a trap, a seed for its tests),
  each naming the phase and PR from its plan.
- **Limits:** what wasn't measured, and the reviewer's findings left open.
- **Time:** how long the spike took, against its time box.

Then report in chat, briefly: the answer, the spec impact, the note's path, and the
check's findings. Then ask the note's questions with the `AskUserQuestion` tool (at most
four per call), the same options in the same order, and wait. The maintainer may also
answer in chat, by the questions' numbers.

When the maintainer accepts the note, in this session:

- tick the spike's box in the file, and update the issue from it (`gh issue edit N
  --body-file …` with the output of `python3 .claude/public_text.py issue-body <file>`);
- if the answer changes the spec, make the spec PR the maintainer agreed to, by AGENTS.md
  *How a change is made*, on a `docs/` branch from `initial-implementation`, with its
  decision file;
- `git worktree remove .plans/worktrees/<slug>`; the branch stays, unmerged;
- once every spike's box is ticked, close the issue (`gh issue close N`);
- end with the **Next for you** block of `.claude/next-steps.md`.

`/impl-plan` reads the notes when it revises the phases that build on them.
