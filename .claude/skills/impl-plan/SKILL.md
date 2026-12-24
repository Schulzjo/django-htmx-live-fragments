---
name: impl-plan
description: Plan work packages in .plans/ - the phases of the initial implementation from the spec report (one file per phase, with a coverage check that places every spec section and required test exactly once), or one package from a source such as a security review or a bug report, with every item of the source given a PR or a reason. Run in a new session.
argument-hint: "[phases to revise, e.g. 3 4; or a source: a file, an issue #N or a URL; default: draft all phases]"
disable-model-invocation: true
---

If `$ARGUMENTS` names a source (a file, an issue `#N`, a URL) rather than phase numbers,
plan one package from it, as *A package from a source* below says. Otherwise draft the
implementation plan of 0.1.0, or revise the phases named here: $ARGUMENTS.
Write files in `.plans/` only: post nothing, write no code, change nothing under `docs/`.

Read first: AGENTS.md (above all *How a change is made*), `docs/spec/index.md`,
`docs/spec/acceptance.md`, and issue #1 (`gh issue view 1`), whose shape every phase plan
follows: Why / After this phase / PRs / Not in this phase / Notes / Done when / Spec.

## Inputs

- **The inventory:** `uv run pytest --spec-report-json=.plans/spec-report.json`, every
  section with its tests by tier, and every required test with the sections it proves.
  The plan accounts for every entry, exactly once.
- **Dependencies:** a section depends on the sections it links to for behaviour it uses.
  What a PR tests never depends on a later PR.
- **`.reviews/ledger.md`, rows with status `deferred`:** a known risk for the
  implementation goes into the phase that writes the tests that show it; the others are
  notes in the phase that builds their section.
- **`.reviews/assumptions.md`:** the scripts under `.reviews/round-*/evidence/` that
  checked the outside behaviour are seeds for the tests that pin it. Name them in the PR
  that writes those tests.
- **What already exists:** merged PRs (`git log` on the base branch, which AGENTS.md's *How a change is made* names), the posted
  phase issues and their ticked boxes (`gh issue list`). A ticked PR is history: keep it.

## Revising

When phases are named with the command, read their files and what changed since they were
written (`git log -p docs/` since the file's date, the spike notes `.plans/spike-*.md`). Change only
those phases, and the coverage file; a PR already merged keeps its place. Say in the
summary what moved and why.

## Each phase plan

`.plans/phase-<n>-<slug>.md`, ready to be posted as the phase's issue:

- **PRs** as a checklist, each `<prefix>/<slug>` by AGENTS.md's branch rules, with:
  the 1–3 sections it implements; the required tests it writes, by their row names; the
  tier of each; the tooling it adds; seeds, in a `Seeds:` bullet; the ledger and
  assumption IDs it settles, in a `Local:` bullet; notes. `Seeds:` and `Local:` are the
  only places for a local path or ID: posting drops them (AGENTS.md, Conventions), so
  everything else, notes and known risks included, reads without them. A PR is small enough to review in one
  sitting: as a guide, at most about 200 lines of code; tests may take as many lines as
  the rules need.
- **Done when:** `--spec-report` shows a marked test for each of the phase's sections
  and `written` for each of its required tests, and the tiers' CI jobs pass.
- Spikes run on `spike/` branches that are never merged; each states its question, the
  result that would change the spec, and a time box.

## The coverage file

`.plans/implementation-coverage.md`: one row per section and per required test of the
report, with the phase and PR that cover it; a list "proposed for EXEMPT", each with a
one-line reason. Exempt a section only if it promises nothing a user could observe the
package doing; when a required test covers its consequences, name that test in the
reason. Check the file against `.plans/spec-report.json` with `.plans/check_coverage.py`
(write it if it's missing, and keep it there), not by reading.

## A package from a source

`.plans/pkg-<slug>.md`, in the shape of a phase file (Why / After this package / PRs / Not
in this package / Notes / Done when / Spec), ready to be posted as the package's issue.
The inventory, the ledger and the coverage file above are for phases; here the source is
the inventory.

- **Read the source in full**, and check each item against the code and the spec on the
  base branch (AGENTS.md): what it claims, whether the repository already says so, and
  what it would take.
- **Items:** a table of every item of the source: its number or title there, its severity
  as the source gives it, and what happens to it: the PR that handles it, or *accepted*
  with the reason (the spec accepts it, it is documented in a named page). An item handled
  only in part says which part goes where. No item is left out: one nobody decided comes
  back in the next review.
- **PRs** as for a phase, each naming the source's items it handles where a phase names
  sections, and the spec sections it changes. A spec edit a PR makes is worded in its
  block, word for word, or in a PR plan the block links: `/impl-pr` doesn't stop for an
  edit that is worded. One that changes behaviour a user sees is also a question for the
  maintainer.
- **A docs PR that gives a configuration to copy** (a bus ACL, a Content Security Policy, a
  proxy block) is planned as code: the tests that show the configuration does what the
  page says, with their tier, and a size. A reader runs it as written, and a review reads
  it as code.
- **A PR plan that already exists** for a branch of the package (`.plans/<branch slug>.md`)
  is kept, and named in the block's `Local:` bullet.
- **A source that stays local** (an unpublished review) is named in a `Local:` bullet; the
  rest of the file says what it showed.
- **A branch of its own:** a package of several PRs that `.claude/auto-run.sh` should work
  through gets the line `Base: package/<slug>` under its heading (AGENTS.md, *How a change is
  made*). Without it each PR targets `main`, and the auto run stops at the first.
- **Done when:** every PR merged, every item has its PR or its reason, and the CI jobs the
  PRs reach pass.

The spec may change in such a package where the source shows it must; *Rules* below holds
otherwise.

## Rules

- The spec is the finished design. Don't review it, improve it or change it, except
  where a source's package words a change, as above.
- Answer from the repository before asking: the spec, the decisions, the merged code,
  `tests/conformance.py`, the ledger. What none of them settles goes under "Questions for
  the maintainer", numbered, each written as AGENTS.md's *Conventions* say a question is:
  a sentence ending in "?", then the options, your recommended one first. A question is
  never a reason to stop.
- Don't add work the spec doesn't ask for, and don't drop work it does. A helper or a
  fixture no section states names the section it serves.
- Use the spec's names exactly: settings, constants, frames, test names.

## Output

The phase files, the coverage file, and a short summary in chat: each phase with its
number of PRs, what moved against the phase files as they were (and why), the coverage check's
result. Then ask the questions with the `AskUserQuestion` tool (at most four per call;
the rest by number in chat), and stop for the maintainer's review. An answer goes into the
file it belongs to under `## Decided`, with its question's number and the date, and the
question leaves *Questions for the maintainer*. A question still open there is asked again
by `/impl-pr` before the package's next PR starts. Once the maintainer
approves, end with the **Next for you** block of `.claude/next-steps.md`.

Never post a new issue: `/impl-pr` posts a phase's issue when the phase's first PR starts
and the phase before it is closed. A phase whose file says `Revise before posting` loses
that line when you revise it. A revised phase that is already posted (its file says
`Issue: #N`) has its issue updated from the file once the maintainer approves the
revision, `gh issue edit N --body-file …` with the output of `python3
.claude/public_text.py issue-body <file>` (it exits 1 on a local reference left outside
`Seeds:` and `Local:`: reword it), with its merged PRs ticked in the file.
