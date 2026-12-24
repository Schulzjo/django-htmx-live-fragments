# Next steps for the maintainer

Every skill that ends a session ends its final message with a block **Next for you**,
built by this procedure; `/next` runs it on its own. The block comes from the state of the
repository, not from what the session remembers: other sessions open PRs, merge nothing,
and leave worktrees behind. Read only; this procedure changes nothing.

## What to read

1. `git fetch -q`, then `git worktree list` and `git status -sb` of the main checkout.
2. **Open PRs:** `gh pr list --state open --json number,title,headRefName,statusCheckRollup`,
   each with its CI result (passing, failing, still running).
3. **Work packages:** `gh issue list --state open`, and in `.plans/phase-*.md` and
   `.plans/pkg-*.md` each file's `Issue:` or `Revise before posting` line. For the open
   package issue with the lowest number, its first unticked PR and the PRs before it:
   merged, open, or not started. A `Base:` line names the package's own branch: its PRs merge
   there, and a last PR brings it to `main`. A package file with neither line is waiting to be
   posted: its first `/impl-pr` posts it.
4. **Spikes:** in `.plans/phase-0-spikes.md`, the unticked spikes, and for each a
   `.plans/spike-<slug>.md` note or none. With all of them ticked, skip this.
5. **Leftovers:** worktrees under `.plans/worktrees/` whose branch is merged or whose spike
   is ticked; rows of `.reviews/ledger.md` still `deferred` though the `Local:` bullet of a merged
   PR's block in a package file names them.
6. **An auto run:** `.plans/auto/status.json` and the last lines of `.plans/auto/run.log`,
   and whether `.plans/auto/lock` exists (a run is going on). A `held` or `blocked`
   outcome is what a session waits for (item 1 below: answer, or act, in the session the
   log names). A `package-done` puts reviewing its digest in `.plans/auto/` before
   starting the next package.

A session that is waiting for answers can't be seen from here. The session running this
procedure knows its own questions; any other is mentioned only as "a session that asked
you questions waits for the answers there".

## The order

1. **What a session waits for:** questions not answered yet, in that session.
2. **PRs to review and merge**, those with passing CI: spec and `docs/` PRs first (plans
   and later PRs are built from them), then in the order their package file lists them. A PR
   whose CI fails goes back to the session that opened it, or to a new `/impl-pr <branch>`.
   The PR of a `package/` branch into `main` is merged with `gh pr merge <n> --rebase`, after
   reading the package's digest: a squash would make one commit of all its PRs. If every PR of
   the package is merged and that PR isn't open, opening it comes first
   (`.claude/skills/impl-pr/SKILL.md`, section 7).
3. **Sessions to start**, each a new session, with its exact command:
   - `/impl-pr`: when the open package with the lowest issue number, or a package
     waiting to be posted, has an unticked PR. If that PR builds on one still open, it
     comes after merging it ("after #21: `/impl-pr`"). Where several PRs of the package
     are left, offer `.claude/auto-run.sh` beside it, in a terminal.
   - `/spike <branch>`: an unticked spike without a note.
   - `/impl-plan <phases>`: a phase whose file says `Revise before posting` once what it
     waits for is done (its spikes ticked, their spec PRs merged).
   - `/impl-plan <source>`: a source with no package yet that the maintainer has
     mentioned in this session (a review, an audit). Never guessed from files.
4. **Housekeeping:** a worktree to remove (`git worktree remove <path>`), a ledger row to
   update.

**In parallel:** `/spike` works in its own worktree and `/impl-plan` writes only in
`.plans/`, so either can run beside one `/impl-pr`. Two `/impl-pr` sessions never run at
once: they share the main checkout, and a package's PRs build on each other. An auto run is
an `/impl-pr` too.

## The block

```
**Next for you**
1. Merge #22 (docs: the listener subscribes in batches): phase 3 is planned from it.
2. Merge #21 (feat: stream connections), CI green.
3. New session: `/impl-plan 3 4`, both spikes accepted and #22 merged.
4. New session: `/impl-pr`, for `feat/catch-up`.
Side by side: 3 and 4. Waiting: phase 3's issue, until phase 2 is closed.
```

- At most five items, in the order to do them, each starting with a verb, with the PR's
  number and title, or the exact command in backticks, and the reason in half a sentence.
- Then one line: which items can run side by side, and what is waiting on what.
- Nothing the session just did, and nothing the maintainer can't act on. When nothing
  waits for the maintainer, say so, and what comes next on its own (CI still running).
