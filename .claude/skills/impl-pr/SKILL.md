---
name: impl-pr
description: Implement one PR of a work package (a phase of the initial implementation, or a .plans/pkg-*.md), end to end - plan (stopping for the maintainer only where it needs a decision), marked tests seen to fail, code, checks, one bounded review, the PR opened for the maintainer to merge. With `auto` (as `.claude/auto-run.sh` starts it), it decides what doesn't need the maintainer and merges its own PR through a fixed gate. Run in a new session per PR.
argument-hint: "[auto] [branch from the package's issue, e.g. fix/security-hardening; default: the next unticked PR]"
disable-model-invocation: true
---

Implement the PR `$ARGUMENTS` of a work package (with none given, the next one:
step 1), following AGENTS.md's *How a change is made*. Read AGENTS.md first; its
non-negotiables, conventions and traps apply to every line you write. If `$ARGUMENTS`
starts with the word `auto`, this run is in **auto mode** (below), and wherever this file
says `$ARGUMENTS` it means the branch after that word, or none.

**Before anything else:** if this conversation already contains work on another PR, stop
and ask the maintainer to start a new session. One PR, one session, one branch. A
`spike/` branch is not built by this skill: `/spike` runs it, and it is never merged.

The package's issue, and the PR's plan once the maintainer approved it, say *what* this PR
builds; the spec says *how it behaves*. You add the code and the tests, never design. The
spec changes only in the words the package or the approved plan give, and where
implementing shows it wrong (section 4): don't review it, don't extend it.

**The base branch** is the one AGENTS.md's *How a change is made* names: the package's own
branch when its file has a line `Base: package/<slug>`, else `main`. `<base>` below stands
for it.

## Auto mode

`.claude/auto-run.sh` starts `/impl-pr auto` PR after PR, each in a background session the
maintainer can follow and answer through Remote Control. Everything below holds, with
these differences:

- **In the main checkout,** as every `/impl-pr`: never `EnterWorktree`, whatever the
  harness suggests. A new worktree lacks the gitignored `.plans/` and
  `.claude/agent-memory/` (the plan, the package files, the reviewer's memory), and the
  driver runs one session at a time. It starts each session with the background guard
  off (`worktree.bgIsolation`); if an edit is still refused, write the status `blocked`
  with the refusal.
- **The last word is a status file.** Before the final message, write
  `.plans/auto/status.json`: `{"outcome": …, "branch": …, "pr": <number or null>,
  "reason": "<one sentence>"}`. The driver reads only this file. The outcomes:
  - `merged`: the merge gate below held and the PR is merged; the driver starts the next.
  - `package-done`: the same, for the package's last PR, with no question of the package
    file left unanswered, and the PR into `main` open (below).
  - `held`: a hard stop waits for the maintainer's answer. Not final: write the final
    outcome once the answer is in and the run is done.
  - `limited`: Claude Code's note that the usage limit is reached arrived. Finish the
    piece in hand as the note allows, start nothing long, and write `limited` with what
    is done and what is left as its reason; never `blocked` for a usage limit. Not final:
    the driver waits for the reset and resumes this session, which goes on where it
    stopped and writes the final outcome when the run is done.
  - `blocked`: the run can't go on without the maintainer. Each "stop and say" before
    section 2 is one, and so are a check that still fails, CI that can't run and a merge
    gate that doesn't hold. The PR, if there is one, stays open.
- **Five stops still ask; the others are decided.** A question of the package file that
  `## Decided` doesn't answer (section 1, step 3) needs the maintainer, and so do four of
  section 2's stops: a change to a non-negotiable or an import non-negotiable 1 doesn't
  allow; a test of a non-negotiable that allows more than it names; a public name the spec
  doesn't list; a proposed split. For those, write the status `held` with the question as its
  reason, send a `PushNotification` if the tool is there, and ask with `AskUserQuestion`
  as section 2 says; the answer is acted on as in any session. Every other stop of
  sections 2 and 4 (a spec edit the package doesn't word, a change to what merged code
  does, a spec that can't be built as written) takes your recommended option: make the
  change the answer would make, name it in the report and the PR description as section 4
  says, and add it to `.plans/auto/decisions.md`.
- **`.plans/auto/decisions.md`** gets, per PR, a heading with the PR's number and title,
  and one line per decision taken without the maintainer, the plan's own questions
  included: "<the question>? Taken: <answer>." A heading written before the PR is open
  names the branch until then; once `gh pr create` gives the number, replace the branch
  with it. Section 6's unreviewed fixes go under the same heading. The maintainer reads it
  at the package's end.
- **CI must finish.** Wait until every check has a result. A failing check is fixed on the
  branch as section 7 says, and pushed; still failing after two such pushes, the run is
  `blocked`. A flake is rerun only as section 7 allows, and its "Known flake" line goes
  under the PR's heading in `decisions.md`, as does that of a flake in a local run
  (section 5). Checks that don't start, a billing or runner notice, or every check failing
  within seconds: `blocked` at once, with what GitHub says.
- **The merge gate:** all of these, checked by commands, not judged.
  1. Every check of `gh pr checks <n>` passes, on the commit pushed last
     (`gh pr view <n> --json headRefOid` equals `git rev-parse HEAD`). A check
     may say `skipping` only as `tests/bus_scope.py` decides: `bus` while it says `none`
     (section 5), and `test`, `browser` and `package` while the PR changes nothing outside
     `.claude/` (`--code` says `false`).
  2. `gh pr view <n> --json mergeable,mergeStateStatus` says `MERGEABLE` and `CLEAN`, and
     the branch is up to date: after `git fetch`, `git merge-base --is-ancestor
     origin/<base> HEAD` succeeds. CI doesn't run again on the merge, so
     the PR's run must have tested the tree the squash commit gets. If it isn't, `gh pr
     update-branch <n>`, `git pull`, and wait for CI again (not a fix push).
  3. No *wrong* finding is left unfixed. A *hollow* or *missing* one in *Notes* is fine.
  4. No hard stop is unanswered, nor any question of the package file, and section 5's
     spec report shows this PR's sections and required tests.
  5. `gh pr view <n> --json baseRefName` says the `package/…` branch that the package
     file's `Base:` line names. Read it right before merging.

  Then `gh pr merge <n> --squash` (the repository takes the PR's title and description as
  the commit), `git switch <base> && git pull`, and check that
  `git log -1 --format=%B` has exactly one `Co-authored-by` line; if not, say so in the
  status's reason (the merge stands). **Nothing in this mode merges into `main`:** a PR of a
  package without a `Base:` line stays open when 1 to 4 hold, and the run is `blocked` with
  "ready to merge, the gate held" as its reason.
- **The report** is section 7's, without the *Next for you* block. In its place, one line:
  what the driver does next ("The auto run goes on with the next PR", or "The auto run
  stops: <reason>").
- **After the package's last PR is merged,** open the PR that brings the package's branch to
  `main`, as section 7 says, and leave it open: its number goes into the status's `reason`,
  with "for the maintainer to merge with `--rebase`". Don't wait for its CI. Tick the last
  PR's box in the package file and its issue, since no later `/impl-pr` does.
- **At `package-done`,** also write `.plans/auto/<the package file's name>-digest.md`, for
  the maintainer's review of the package: each PR of the package with its number, title
  and size; the spec edits; the package file's `## Decided` answers; the package's lines of
  `decisions.md`; the review findings left unfixed; the
  unreviewed fixes, each with its PR and the lines to read; the known flakes still open,
  those of local runs included. At most two screens, with links rather than copies.

## 1. Find the PR and read what it builds

If the working tree isn't clean, stop and say what is in it. Find the PR's block (step 1; the
package files are local, so any branch shows them), and with it `<base>`. Then `git switch
<base> && git pull`: the previous session leaves its branch checked out, and what is merged is
read from this branch. A package branch that exists neither here nor on `origin` is created by
the package's first PR: `git fetch && git switch --no-track -c <base> origin/main && git push
-u origin <base>`.

1. **The PR's block:** in the package file, `.plans/phase-*.md` or `.plans/pkg-*.md`, whose
   checklist names `$ARGUMENTS`. With no branch given, take the first unticked PR of the
   package whose issue is open and has the lowest number; with no package's issue open,
   of the package file with neither an `Issue:` nor a `Revise before posting` line (if
   several have neither, stop and ask which). `.plans/phase-0-spikes.md` holds spikes, not
   PRs: skip it. A package whose PRs are all merged into its branch waits for the maintainer
   to merge that branch into `main`: stop and say so. Say which PR you took. A package from a source may name the source's items
   where a phase names sections; read the source too. The
   block names the sections it implements, the required tests it writes, their tier, the
   tooling it adds, seeds and notes. If no block names this branch, stop and say so.
2. **The package's issue**, which you keep current with `gh`; the file's `Issue: #N` line
   names it:
   - **No `Issue:` line yet:** if the file has a line `Revise before posting`, stop and say
     that `/impl-plan` must revise the package first. If a phase before it still has an
     open issue, stop and say so. Otherwise post it: `gh issue create --title "<the file's
     heading>" --body-file <the output of python3 .claude/public_text.py issue-body FILE>`,
     add `Issue: #N` under the file's heading, and say so.
   - **Tick what is merged:** for each unticked box of the issue whose branch has a merged
     PR (`gh pr list --state merged --head <branch>`), tick it in the file and update the
     issue from it (`gh issue edit N --body-file …`, the body made the same way).
3. **The package's questions:** each question under the file's "Questions for the
   maintainer" that its `## Decided` section doesn't answer is asked now, before this PR's
   plan, with the `AskUserQuestion` tool as section 2 asks (the file's
   options, the recommended one first). Write each answer into `## Decided` (create it
   after *Not in this package*): the question's number, the answer, and the date; then
   drop the question from the questions section, and fix every line of the file that
   named it ("question 1") to say what was decided. Update the issue from the file as in
   step 2. An answer that adds a PR or drops one is a change of the package: stop and say that `/impl-plan` must revise it.
4. **Earlier PRs of the package** are merged: `git log --oneline` on `<base>`
   shows them. If one this PR depends on isn't, stop and say which.
5. **Read in full:** each section the block names; the sections they link to for behaviour
   this PR uses; the decisions their `**Why:**` lines link; the seed scripts the block
   names (they checked the outside behaviour the tests pin, in `.reviews/assumptions.md`).
6. **Where things stand:** `uv run pytest --spec-report-json=.plans/spec-report.json`, and
   the entries for this PR's sections and required tests.

Answer from the repository before asking: the spec, the decisions, the code already
merged, `tests/conformance.py`, the ledger. Ask only what none of them settles.

## 2. Write the plan, and stop if it needs a decision

**A plan the maintainer approved:** if `.plans/<branch name without its prefix>.md` exists
and has a `## Decided` section, don't rewrite it. Read it as the plan, and check it
against what merged since the file was written (`git log --since` its date on `<base>`)
and against the stops below. A stop the plan words or decides is settled: its spec edits,
in the words it gives, and its answered questions. A stop it doesn't settle stops, as
below. Then go on with section 3. A plan file without that section is a draft: write the
plan as below, keeping from it what still holds.

Otherwise write `.plans/<branch name without its prefix>.md`, at most about one screen:

- **After this PR:** one or two sentences on what exists that didn't before, and what it
  doesn't do yet that a reader might expect (which later PR brings it).
- **Builds:** the sections and the required tests, exactly as the block names them.
- **Tests:** for each test, its name, its markers (`spec(...)`, `required(...)` where the
  block names a required test, and that row's section), its tier, and the rule it proves in
  one line, quoted from the spec where a sentence states it.
- **Code:** the files created or changed, every public name added, and every import from
  outside the package, Django and the standard library. A public name the spec doesn't
  list needs a decision file (non-negotiable 6): don't plan one, ask.
- **Size:** an estimate of the lines of code and of tests. Above about 200 lines of code,
  propose a split into two PRs, each with its own sections and tests; tests may take as
  many lines as the rules need.
- **Wrong use and unkind conditions:** what the user can get wrong in what this PR touches
  (`async def`, a wrong type, a forgotten `return`, the same thing twice) and what happens
  then; which of AGENTS.md's unkind conditions (a page that never stops changing,
  PostgreSQL, a distant bus with many connects, the user's own `TestCase`) a test runs under.
- **Hard to test:** each rule you think no test can prove, with the reason. This is a
  claim for the reviewer to try with a mutant (section 6), not a decision: plan no gap.
- **Questions:** where the spec leaves a choice this PR can't avoid, or seems to say two
  things. A spec silence that would hide an error (a failure nothing logs or raises) is a
  question here, never only a note. Each is written as AGENTS.md's *Conventions* say a question is: a sentence
  ending in "?", then the options, your recommended one first. None is a reason not to
  finish the plan. A choice you made that nobody needs to decide goes under *Code* or
  *Tests*, not here.

Then stop only if the plan has one of these:

- a spec edit. One the package file or an approved plan names, in the words it gives, is
  not one: it was approved with them;
- a public name the spec doesn't list (it needs a decision file: non-negotiable 6);
- a proposed split;
- a change to what code an earlier PR merged does. An addition the package names (a new
  export, a new step in `ready()`) is not one;
- a change to a non-negotiable in AGENTS.md, or an import non-negotiable 1 doesn't allow;
- a test of a non-negotiable that allows more than the non-negotiable names: a scan in
  `tests/test_boundaries.py` that allows one more module, function or call, or a check
  that accepts more than before. Allowing what the non-negotiable itself names (the stream
  view reading client data) is not one.

If it stops, say in one line that the plan is ready, with its path, then ask with the
`AskUserQuestion` tool (at most four questions per call): first what made it stop, as a
question ("May the scan in `tests/test_boundaries.py` allow `checks.py` to call
`get_template`?"), then the plan's questions. Each option says what follows from it, and
the recommended one comes first. Nothing below starts before the answers; an answer that
changes the plan changes the file first. Otherwise say in one line that the plan is written, and go on with section 3:
each question takes your recommended answer, and the final report lists them (section 7)
for the maintainer to override.

## 3. Tests first, seen to fail

1. Create the branch from an up-to-date `<base>`:
   `git switch <base> && git pull && git switch -c $ARGUMENTS`.
2. If the plan has a spec edit (where implementing taught something, or a wording the
   package or the approved plan words), make it first; it goes in the PR's first commit (AGENTS.md step 1).
3. Create each new module the plan names as an empty file, so that a test file fails
   test by test, not as a whole on one `ImportError`.
4. Write the tests of the plan, marked as planned, by AGENTS.md's *Writing tests*. Run them and see each one fail **for
   the reason the rule gives**: an assertion about the behaviour, or the missing name the
   PR adds. A test that passes now proves nothing about this PR: fix the test. The one
   exception is a test that something is absent (no exception class, no second reader):
   say so. Save the output to `.plans/<name>.red.txt`.

## 4. The code

Implement until the planned tests pass, and nothing beyond the plan. While doing it:

- **Where the spec and the code disagree**, the spec wins. If implementing shows the spec
  is wrong or can't be built as written, stop and ask: the fix is a spec edit, and maybe a
  decision file, which the maintainer decides. Never let the code quietly differ.
- **Where the spec leaves a choice open** that a user or another section could observe
  (an order, a default, what happens first), the code doesn't settle it alone. Plan it as a
  question with the spec edit that would pin it. If it comes up after the plan, make that
  spec edit with a test that pins the choice, and name it in the report and the PR
  description, where the maintainer accepts or reverses it.
- **Everything this PR needs to merge goes on its branch**, never into a separate PR:
  a spec sentence that implementing showed out of date (its own commit, once the code
  exists; named in the report and the PR description), and a fix for any check that
  fails, even in a test this PR didn't write. Don't offer a separate PR for either; the
  maintainer asks for one if wanted.
- **A test that needs more than the plan named** (a fixture, a test-project model) is
  fine; say which test needs it.
- **Comments** follow AGENTS.md's conventions: a non-obvious present fact, no history.

## 5. The checks

In this order, all of them, and fix until they pass. Every test run, a scratch test or a
copy of the repo included, has a hard limit: `timeout -k 10 <seconds> <command>`, about
twice its usual length (40 minutes for the whole bus tier). A run that hits it hangs:
find where before running it again.

A test that fails here and passes when it is rerun, with nothing changed in between, is a flake
to record, not a pass, also when the PR can't have caused it. Before the rerun, keep the
failure's output: the next run may not show it again. The test gets section 7's "Known flake" line,
with "local run" for where it failed, in the PR description's *Notes* and the report. Section 7's
exception holds too: a failure that shows a guarantee broken is no flake.

1. `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ruff format .`,
   `uv run mypy`.
2. `uv run pytest`, the whole server tier. Then `-m bus` (with `docker compose up -d
   --wait` and `LF_TEST_BUS_URLS` as AGENTS.md shows) as far as CI's `bus` job will run
   it: `{ git diff --name-only <base>; git ls-files --others
   --exclude-standard; } | python3 tests/bus_scope.py` says `full`, `workers` or `none`.
   - `workers` (only the workers load the change, such as most of the test project): the
     files `python3 tests/bus_scope.py --tests workers` names, about 2 minutes.
   - `full`: the whole tier, about 25 minutes. Until the review's last fix, run only the
     bus files the change touches; the whole tier once, after that fix, before the push.

   Either one runs alone. A reviewer pass may run bus tests on the same servers, and the
   two runs then fail each other's tests. So no bus run starts while a reviewer pass is
   running, and no reviewer pass starts while a bus run is.
   `-m browser` if the PR touches that tier, and whenever non-negotiable 5 asks for it.
3. `uv run pytest --spec-report`: each of this PR's sections shows its marked tests and
   each of its required tests says `written`. If not, the PR isn't done.
4. If the PR's block names a mutmut run: add the modules it names to `only_mutate` in
   `[tool.mutmut]` (that line is part of the PR), then `uv run mutmut run` and
   `uv run mutmut results`. Keep the survivors in those modules for the review.

## 6. One review, at most two passes

Start **one `reviewer` subagent** with a fresh context. Give it the branch's diff against
`<base>` (with the untracked files), the plan, and the sections it
implements. Ask it to show each *hollow* finding with a mutant: the rule broken in a
scratch copy of the code, and the tests still passing. A mutant is a mistake someone could
make in good faith while changing the code: a check dropped, a step moved, a value read
from the wrong place. A structural scan (`tests/test_boundaries.py`) is a tripwire for those
mistakes; a mutant written only to slip past it (`getattr` with a string, an alias, a read
through an object another function returns) is not a finding. Give it mutmut's survivors,
if section 5 ran it: each is a *hollow* or *missing* finding, or an equivalent mutant the
reviewer says is one; its own mutants then go where mutmut doesn't look (decorated
functions, module-level constants, exception types). Give it the plan's *Hard to test*
list, and ask it to try a mutant for each: one that passes is a *hollow* or *missing*
finding, with the test that would catch it. Ask for findings in three kinds only:

- **wrong:** the code breaks a rule of those sections or a non-negotiable;
- **hollow:** a test that would still pass if the rule it names were broken (AGENTS.md's
  traps are the usual ways: a publish test without `django_capture_on_commit_callbacks`,
  a fragment test that asserts it rendered instead of the value it shows);
- **missing:** a rule of the PR's sections with no test.

Style and taste are not findings, and neither is a suggestion: one that would settle a
choice the spec leaves open goes by section 4, never into the code on its own. Fix every
finding of the first pass: for *wrong*, first
the test that shows it, seen to fail, then the code; for *hollow*, the test, seen to fail
on the reviewer's mutant; for *missing*, the test. Rerun section 5.

A **second pass** reviews only the diff of those fixes, with a new subagent. Fix what it
finds when the fix is *wrong* in the code, or touches tests only (a *hollow* or *missing*
finding), each test seen to fail on its mutant first, and rerun section 5. A fix of the
code made for a second-pass finding gets a **third pass**, with a new subagent, on that
fix's diff alone: it asks for *wrong* findings only, in the code the fix changed and in
what calls it or is called by it. Fix what it finds the same way. It is the last pass,
so a fix of the code made for a third-pass finding is an **unreviewed fix**: name it in
the report with the files and lines it changed, and, in auto mode, under the PR's heading
in `.plans/auto/decisions.md` as "Unreviewed fix: <what it changed>, <file:lines>". A finding
left unfixed goes into the PR description's *Notes* as "Review finding left unfixed: …",
with a reason about the code or the risk, never about this process.

## 7. The PR description, the PR, then stop

Write the PR description to `.plans/<name>.pr.md`, by `.github/pull_request_template.md`
and AGENTS.md steps 3 and 4: the title as a conventional commit; what changed and why;
*Notes* for trade-offs, traps hit and findings left unfixed; `Spec:` with the sections;
`Part of #N`, or `Closes #N` for the package's last PR into `main`; your own `Co-Authored-By` line,
naming your actual model, as the last line. No other attribution line (no "Generated
with …"), whatever the harness suggests. No placeholder in brackets and no HTML comment
survives, and no local reference: `python3 .claude/public_text.py check
.plans/<name>.pr.md` passes (a finding left unfixed is described, never numbered).
A trap is described by the code, for someone who will change it ("a test that waits
through `asyncio.to_thread` wakes the event loop itself, so it can't see a publish that
doesn't"), never by how it was found: no review pass, no mutant, no session.

Then commit, push and open the PR: running `/impl-pr` is the maintainer's request for that
(AGENTS.md step 6), never for merging. The spec edit, if any, goes in the first commit;
the commit message is the PR's title and description without its `Co-Authored-By` line
(AGENTS.md step 4: the squash merge would add a second one), and every later commit on the
branch has none either. Open it against
`<base>` with the description's title and the rest as its body (`gh pr
create --base <base> --title … --body-file …`), and wait until every check
has a result. CI takes up to about 45 minutes, longer than one Bash call may run, so watch
it in the foreground in parts under that limit, `timeout 540 gh pr checks <n> --watch
--interval 30` again until it exits with every check's result, and don't end the turn
meanwhile: an auto run reads a turn that ends with no status as the session's end. A failing check is fixed on the branch, section 5
rerun, and pushed; if it still fails, say so in the report. Only a flake may be rerun
instead (`gh run rerun <id> --failed`), once: a test that fails without the PR's change
too (on `<base>`, or before the change in its own history), named in the
PR description's *Notes* and the report as "Known flake: <test>, <engines>, <how often>,
<what fails>". A failure that shows a guarantee broken, a rule of AGENTS.md or an
invariant of `docs/spec/acceptance.md` (two streams open on one page, a response without
the wrapper), is never a flake to rerun, however rarely it shows: it is fixed, or it is the
report's first line and, in auto mode, the run is `blocked`. A fix that adds or changes a
test is a test written to turn CI green, so before its push a new `reviewer` subagent
reviews that fix's diff as section 6's second pass does, and its findings are handled
the same way. CI that didn't run (checks
that never start, a billing or runner notice) is the report's first line.

**The PR of a package's branch into `main`** is opened once every PR of the package is merged
into the branch: by the auto run, or when the maintainer asks. `gh pr create --base main
--head <base>`, with the package's heading as its title. Its body says in a few lines what the
package brings, lists its PRs, and ends with `Merge with a rebase: each commit is one PR.`,
`Closes #N` and your `Co-Authored-By` line. It passes `public_text.py check` like any other. If
GitHub says it conflicts with `main`, say so in the report: the maintainer decides.

Then report in chat, briefly:

- the PR's link, and its CI result;
- the tests: how many, seen to fail first, now passing;
- the checks run, and the tiers;
- the review: findings per pass, what was fixed, what is in *Notes*;
- the size: lines of code and of tests (`git diff --stat`);
- any spec edit, and any question still open;
- if the plan didn't stop: its questions, each as "<the question>? Taken: <answer>", so the
  maintainer can override one in a line.

End the report with the **Next for you** block of `.claude/next-steps.md`, built from the
repository's state after this PR opened.

Stop there: the maintainer reviews the PR and merges it, or asks for changes in this
session. In auto mode the merge gate decides instead, and the status file comes last. The PR's box in the package's issue is ticked by the next `/impl-pr` once the PR is
merged (step 1).
