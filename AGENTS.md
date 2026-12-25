# AGENTS.md

Instructions for anyone changing this repository, human or LLM.

`django-htmx-live-fragments` lets a Django app declare server-rendered fragments that
refresh in every open browser when the data behind them changes. What it does is in
[`docs/spec/`](docs/spec/index.md); why, in [`docs/decisions/`](docs/decisions/). Read the
spec file for the area you're changing before changing it.

## Commands

```bash
uv sync                                  # create the venv with every dev tool
uv run pytest                            # the server tests: in-process, no browser
uv run pytest tests/test_package.py::test_system_checks_pass   # one test
uv run --with 'django>=5.2,<5.3' python -m pytest   # on another Django; the bare pytest script ignores --with
LF_TEST_DATABASE_URL=postgres://lf:lf@127.0.0.1:16432/lf uv run pytest --nomigrations   # the server tests on PostgreSQL (docker compose up -d --wait postgres)
uv run playwright install                # once: the browsers the browser tests drive
uv run pytest -m browser                 # the browser tests, in Chromium
uv run pytest -m browser --browser firefox --browser webkit    # in the other engines
uv run pytest -m browser tests/browser/test_harness.py         # one file: -m browser is always needed
docker compose up -d --wait              # Redis 7, Redis 8, Valkey 8, PostgreSQL, Toxiproxy, nginx and Caddy
export LF_TEST_BUS_URLS=redis7=redis://127.0.0.1:16377/0,redis8=redis://127.0.0.1:16378/0,valkey8=redis://127.0.0.1:16388/0
export LF_TEST_TOXIPROXY=http://127.0.0.1:18474
export LF_TEST_POSTGRES=postgres://lf:lf@127.0.0.1:16432/lf   # for the browser tests that cut the database off
export LF_TEST_PROXIES=nginx=https://localhost:16443,caddy=https://localhost:16444   # the browser tests behind them
uv run pytest -m bus                     # the bus tests; skipped while the variable is unset
uv run pytest -m browser                 # with these variables, also the fault-injected browser tests
export LF_TEST_WORKER_HOST=0.0.0.0       # for those, under Linux's Docker: it reaches a worker only on an interface
uv run pytest -m capacity                # 1,000 streams on one worker, measured; needs the bus and PostgreSQL
LF_TEST_SOAK_SECONDS=86400 uv run pytest -m capacity tests/capacity/test_soak.py   # the 24-hour soak, by hand
uv run ruff check . --fix                # lint, with fixes
uv run ruff format .                     # format (also formats Python blocks in Markdown)
uv run mypy                              # type-check src/ and tests/, strict
uv run pre-commit run --all-files        # every hook, as CI runs them
uv run pytest --spec-report              # each spec section and required test, and the tests proving it
uv run pytest --spec-strict --spec-report   # fail while a section or a required test has no test, as CI does
uv run mutmut run && uv run mutmut results   # mutants of the modules in [tool.mutmut]; by hand, no gate
.claude/auto-run.sh --max-prs 4          # /impl-pr auto, PR after PR, within one package, from the main checkout (--help)
```

Before handing work back, run, in order: `ruff check --fix`, `ruff check`, `ruff format`,
`mypy`, and the tests you touched. CI runs on each pull request and each push to `main`.
It runs the full matrix (Python 3.12–3.15 × Django 5.2, 6.0, 6.1), the
browser tests in Chromium, Firefox and WebKit, and as much of the bus tier as the change
needs. `tests/bus_scope.py` decides, the same way locally and in CI:
- `full` (about 25 minutes) for anything the bus tests import, the test settings and the
  package's code;
- `workers` (about 2 minutes, the tests that serve the test project from real workers) for
  what only the workers load, such as the rest of the test project;
- `none` for docs, `.claude/`, browser tests and the client's JavaScript.

A browser test lives in `tests/browser/` and runs against the test project served by
uvicorn in a subprocess (the `live_url` fixture). It changes data through the server, never
through the ORM in the test process: the two don't share a database.

## Layout

```
src/django_live_fragments/   the package: Django and the standard library only
tests/                       the package's tests
tests/browser/               the tests that need a real browser (Playwright)
tests/bus/                   the tests that need a real Redis or Valkey server
tests/capacity/              the load driver and the capacity rows, measured and recorded
tests/project/               a minimal Django project the tests run against
docs/spec/                   the contract: what the package does
docs/decisions/              why, one file per decision: <date>-<slug>.md
```

## How a change is made

**The base branch is `main`**, the repository's default branch: every PR targets it, except
the PRs of a package with a branch of its own. The package file then has the line
`Base: package/<slug>` under its heading, and that branch is the base of the package's PRs.
Each is squashed into it, and once all are in, one last PR brings the branch to `main`,
**merged by the maintainer with a rebase** (`gh pr merge <n> --rebase`), so that every PR stays
one commit there. While a package branch is open, other PRs wait, or `main` moves away from
under it. The skills and the reviewer say *the base branch* and mean this paragraph. Until
0.1.0, the spec on `main` is the complete design of 0.1.0, already written; a PR edits it only where
implementing taught something, or where a work package (below) words the change.

**Work comes in packages.** A work package is one issue, landed as several PRs small enough
to review in one sitting, planned in `.plans/pkg-<slug>.md` (the phases of the initial
implementation, `.plans/phase-<n>-<slug>.md`, are packages too). A package comes from the
spec or from a source outside it, such as a security review or a bug report; one from a
source lists every item of it with what happens to it: a PR, or accepted with the reason.

**The decisions dated 2026-11-07 are the seed:** the design of 0.1.0, recorded together,
so their order means nothing and none supersedes another. Until 0.1.0 is tagged they are
edited or renamed in place when the design changes, keeping them consistent with each
other and with the spec. From 0.1.0 every decision is immutable, and a change of mind is a
new, later-dated file that supersedes the old one.

1. **The spec first.** A user-visible change starts as an edit to `docs/spec/`, written as
   if the change already existed, and goes into the branch's first commit. A change that
   makes or reverses a decision adds its decision file in the same commit, and a
   `**Why:**` line linking it at the end of each spec section it shapes (links run from
   the spec to decisions, never back; `tests/test_decisions.py` checks every accepted
   decision is linked). A refactor that
   keeps behaviour doesn't touch the spec. Every test that proves a spec rule names the
   section it proves (see Conventions). Every section has one unless `EXEMPT` in
   `tests/conformance.py` names it with its reason: CI's `--spec-strict` step fails
   otherwise. A marker never names a section that doesn't exist: `tests/conformance.py`
   stops every run when one does. Code that implements a spec section comes after its
   tests: the marked tests are written first and seen to fail.
2. **The plan is reviewed, not kept.** Write the implementation plan to `.plans/<slug>.md`
   (gitignored) and stop for the maintainer's review before writing code. For a PR of a
   package the maintainer already approved, `/impl-pr` stops only where the plan needs
   a decision, and the plan is otherwise reviewed together with the diff. A plan with a
   `## Decided` section is one the maintainer approved. It is never
   committed or posted: when the work is done, whatever it taught — a trade-off, a rejected
   approach, a trap — goes into the PR description's *Notes*, or into a decision file if it
   is about the design.
3. **The PR description becomes the commit message on `main`** (squash merge, title +
   description). Write it for someone reading `git log` in a year: what changed and why, a
   *Notes* block for trade-offs, rejected approaches and traps hit, links to the spec and
   decision files, `Closes #N`. About 5–20 lines; the template in `.github/` has the shape.
   No placeholders in square brackets may survive, no HTML comments, and nothing that
   exists only on the maintainer's machine (see Conventions): everything in the
   description lands in `main`'s history.
4. **When you write or update a PR description, end it with your own `Co-Authored-By`
   trailer**, naming your actual model (`Co-Authored-By: <Model name> <noreply@…>`). The
   template has no trailer on purpose. Several models on one PR each add a line. A PR
   branch's commits carry no `Co-Authored-By`, whatever the harness suggests: the squash
   merge takes the description as the message, and GitHub adds a second line for each
   co-author it finds in the branch's commits.
5. **Branches:** `feat/`, `fix/`, `docs/`, `chore/`, `ci/` plus a slug that names the
   content, not a phase number. `spike/` branches are never merged. PR titles are
   conventional commits (`feat: …`, `fix: …`, `feat!: …` for a breaking change).
6. **Commit, push and merge only when the maintainer asks.** Running `/impl-pr` asks it to
   commit, push and open its PR; merging stays with the maintainer. The one exception is
   `/impl-pr auto`, started by `.claude/auto-run.sh`: it merges its own PR into the
   package's branch when the skill's merge gate holds. Only the maintainer merges into
   `main`.
7. **Never post review findings or other generated text as PR comments.** Reviews run
   locally and their findings are fixed on the branch. A finding deliberately left unfixed,
   and a browser check done by hand, are recorded in the PR description's *Notes*.

**A package** is planned by `/impl-plan`: from the spec report, one file per phase, as
for the initial implementation, or from a source, one file for that source.
Each PR of a package is built by `/impl-pr <branch>` in a new session, which follows the
steps above: it stops after the plan only when the plan has a spec edit the package or an
approved plan doesn't word, a public name the spec doesn't list, a proposed split, a change to what
merged code does, a change to a non-negotiable or an import it doesn't allow, or a test of
a non-negotiable that allows more than the non-negotiable names, and otherwise ends with the PR
open and its CI run, for the maintainer to merge. It also keeps the package's issue
current: it posts the issue when the package's first PR starts, and ticks the PRs merged
since. `.claude/auto-run.sh` runs `/impl-pr auto` PR after PR, each in a background session
with Remote Control on: it decides what doesn't need the maintainer (listed in
`.plans/auto/decisions.md`), asks only for a non-negotiable, a public name or a split,
merges each PR whose gate holds into the package's branch, and stops at the package's end
with a digest and the PR into `main` for the maintainer's review. For a package without a
branch of its own it stops at the first PR, which waits for the maintainer. A phase-0 spike is run by `/spike <branch>` in a new session, in a worktree of its
own, and ends with a note for the maintainer's review. Every skill ends with what the
maintainer does next, by [`.claude/next-steps.md`](.claude/next-steps.md); `/next` says
it at any time.

**Reviewing the spec as a whole** follows the cycle in [`.claude/spec-review.md`](.claude/spec-review.md):
three phases in a fixed order (`/spec-review-correctness`, `/spec-review-buildable`,
`/spec-review-simplify`). A phase is one wide review by parallel reviewers with fixed
assignments, the maintainer's decision on every finding, `/spec-fix` for the fixes, and
`/spec-verify-fix`, which checks only what the fixes changed; the phase ends when that
check brings no new blocker or major that happens in normal use, and at the latest after
the second check, with what is left recorded as known risks for the implementation. Each
review and each check runs in a new session.
Findings and decisions live in `.reviews/ledger.md`, the outside behaviour the spec relies
on in `.reviews/assumptions.md`; both stay local.

## Non-negotiables

Each rule exists because breaking it produces a failure that tests, as normally written,
don't catch.

1. **The package imports Django, the standard library and itself. Nothing else.** Django's
   own dependency `asgiref` counts as Django: it is where `sync_to_async` lives, and Django
   pins its version. The optional client libraries (`valkey`, `redis`) are imported in
   `backends/pubsub.py` and nowhere else. The package never imports `tests` or an example
   app. `tests/test_boundaries.py` enforces it.
2. **Client-supplied data is read in exactly two places**, the stream view and the refresh
   view, and every value is validated or handed to `allowed()`
   ([`security.md`](docs/spec/security.md#trust-model) lists the values). The browser
   names fragments, never topics, and no HTML travels on the stream. A third reader of
   client-supplied data needs a decision file.
3. **One render path.** `render_fragment(fragment)` is the only function that renders a
   fragment, and every caller emits the wrapper with its `hx-*` and `data-lf-*`
   attributes. A response without the wrapper works once, and then the fragment is deaf.
4. **Every publish is `refresh()`**, which defers to `transaction.on_commit(…, robust=True)`.
   Tests of anything that publishes use `django_capture_on_commit_callbacks(execute=True)`,
   plus one `transaction=True` test asserting that a rollback publishes nothing: under
   pytest-django's default `django_db` nothing commits, so a naive test passes for the
   wrong reason.
5. **Browser-verify anything that changes a swap, the wrapper, the client script or the
   stream.** Server tests prove response bodies; they can't see a stale DOM node, a
   fragment that stopped being subscribed, or a swap that landed nowhere.
6. **No new runtime dependency, extra, setting, system check or public name without a
   decision file.** The ones in the spec before 0.1.0 are the starting set, recorded there;
   the rule applies to every addition. Settings are read in `conf.py` and nowhere else. A feature that adds
   more than two concepts a user must learn ships as a separate package.
7. **The honest limit stays true and visible.** A write that doesn't call `refresh()`
   refreshes nothing — including `QuerySet.update()`, `bulk_create()` and raw SQL. Don't
   make it look otherwise, and don't delete the test that shows it.
8. **`allowed()` is called in `is_allowed()` only**, which fails closed: a value that isn't
   `True` or `False` raises. A direct call passes every test written with a well-behaved
   fragment. `tests/test_boundaries.py` enforces it.

## Conventions

- **A question to the maintainer is a question:** one sentence ending in "?", which
  makes sense without the plan or note open and names what it is about. Under it come the
  options, the recommended one first with its reason in a line, each saying what it
  changes. A choice you made that nobody needs to decide is not a question; it goes into
  the plan or the PR's *Notes*.
- **Public text names nothing that exists only on the maintainer's machine**: no path
  into `.plans/` or `.reviews/`, no reviewer memory, no ledger or assumption ID (`F-078`,
  `A-108`). Issues, PR descriptions and every tracked file but AGENTS.md and `.claude/`
  (which describe the local workflow) say what the evidence showed instead. A package file
  keeps its local references in `Seeds:` and `Local:` bullets, which
  `python3 .claude/public_text.py issue-body` drops when it posts the issue;
  `python3 .claude/public_text.py check` checks any other text. A pre-commit hook checks
  the tracked files, and the `pr-text` workflow each PR's description.
- **Comments state a non-obvious present fact**, in the present tense, in one to three
  lines, and link to the spec or a decision when the reason is longer. No history ("used
  to", "was changed in"), no phase numbers: history goes in decision files and commit
  messages.
- **Every test that proves a spec rule is marked** with the section it proves, written as
  the link: `@pytest.mark.spec("stream.md#limits-on-the-connect-path")`. The anchor is
  required; a file name alone is rejected. A test that is one of the
  [required tests](docs/spec/acceptance.md#required-tests) is also marked with the name in
  its row, `@pytest.mark.required("idle subscription")`, and must carry the `spec` marker
  for the section that row links.
- **Write Python 3.12.** Development runs on 3.14; ruff and mypy are pinned to 3.12 so
  newer syntax fails locally. Annotations are evaluated eagerly on 3.12 and 3.13, so a
  name used only in annotations must still be importable at runtime unless the module uses
  `from __future__ import annotations`.
- **Django templates:** `{# … #}` is single-line only; across two lines it renders as text,
  with a 200, on every page. Use `{% comment %}…{% endcomment %}` for anything longer. A
  typo'd `{{ var }}` renders as an empty string, and `{% if a == b %}` doesn't coerce types.
- **An `except` that hides an exception logs it, or a comment says who does.**
- **A "must" in the spec says what happens otherwise**, and a test shows it. A debounce in the
  spec names its longest wait. A lock held across a network call names its throughput, in the
  PR's *Notes* and in [the limits](docs/spec/backends.md#what-a-backend-does).

## Writing tests

A test proves its rule only if breaking the rule makes it fail. Where that is in doubt,
break the rule in a scratch copy and run the test against it (a *mutant*): a mistake made
in good faith, such as a check dropped, a step moved or a value read from the wrong place.

- **Assert what only this rule produces.** A substring that another error message also
  contains, or a bad value that a later check rejects anyway, passes with the rule gone.
  Assert the message's prefix (`LIVE_FRAGMENTS['KEY']`) and give each case its own reason
  to fail.
- **Trust a caught mutant only when the test that is meant to catch it does so alone.**
  Test order, a cached setting from the test before, or SQLite reusing a primary key can
  catch it by accident: run that test alone, or the suite without it.
- **Access control:** in a test that another user's key gets a 403, the requester owns an
  object too, or a lookup that ignores the key also finds nothing. Validation that holds
  whatever `allowed()` says is also tested with `allowed()` false.
- **"Comes only from X":** send the value through every other source as well: the query
  string, a header (htmx sends its own `HX-*`), a cookie, the body.
- **A rule about every path is tested on every path** its section names: `Client` and
  `AsyncClient`, the ASGI handler, the tag and the refresh view.
- **"Does nothing else":** the probe overrides and records every hook, and asserts after
  the last call, not between calls.
- **"Exactly these, no more":** count what the rule counts (the check registry, not the
  check IDs), and add a test for one more.
- **"Never normalised":** test with a well-formed value a normalisation would change
  (mixed case, `0`), not only with malformed values that fail before it.
- **Regexes:** the bad cases include a non-ASCII digit (`٣`), and the good cases a
  one-character value; otherwise `\d` for `[0-9]` and `+` for `*` pass.
- **A test double raises what the real dependency raises.** redis' and valkey's
  connection and timeout errors are not `OSError`s, so a fake raising the built-in
  `ConnectionError` passes an `except OSError` that a real bus failure falls through.
- **An exception that must propagate** is asserted with `pytest.raises` and the default
  test client. `Client(raise_request_exception=False)` also passes a view that swallows
  it into a 500.
- **Wrong use:** for each public method, setting and tag a change touches, test what happens
  when the user gets it wrong (`async def`, a decorator that returns something else, a
  forgotten `return`, a wrong type, the same thing twice), not only what a wrong request gets.
  A contract has two ends: what checks one checks the other.
- **Bad input goes to every backend:** `MemoryBackend` takes what `PubSubBackend` rejects.
- **Conditions as unkind as a user's:** a page that never stops changing, PostgreSQL, a bus
  tens of milliseconds away with many connects at once, the user's own `TestCase`. A test that
  needs a workaround for the package's behaviour asks whether a user's test needs it too.
- **An order or a race:** hook the step the rule is about (slow it, or run the competing
  call from inside it). Slowing the step next to it doesn't widen the window, and a lock
  with two halves needs a mutant for each half.
- **A time bound:** put the wrong answer far from the right one, then keep the bound
  loose. To tell `CONNECT_TIMEOUT` (0.3 s) from `PUBLISH_TIMEOUT`, set `PUBLISH_TIMEOUT`
  to 10 s and assert under 5 s, not under 1 s: a loaded CI runner stalls a request for a
  second. Measure from the step the rule is about, not from the request.
- **The scans in `tests/test_boundaries.py`** are tripwires for honest mistakes (an
  import, a direct read, a call in the wrong function), not proofs against deliberate
  evasion: don't extend them to `getattr` by string or aliases.
- **Every test has 30 seconds** (pytest-timeout, `pyproject.toml`). A test that waits on
  purpose, like one of the client's 30 s timer, sets its own `@pytest.mark.timeout(n)`;
  any other test past a third of its limit is named at the end of the run
  (`tests/timeouts.py`), and CI prints the ten slowest of each job. A test still running a
  minute past its limit, such as a teardown that hangs after the timeout failed the test,
  ends the run with every thread's stack.
- **mutmut** mutates the modules in `[tool.mutmut]`'s `only_mutate`. It skips decorated
  functions, module-level constants (the regexes) and the exception types in `except`;
  mutants for those are written by hand. `process_isolation = "forkserver"` is needed on
  macOS, where `fork` reports the survivors as timeouts.

## Traps

Each of these shipped green once and was found some other way.

- **The client libraries' defaults hide a dropped subscription or break an idle one.**
  Retries let a client reconnect and resubscribe by itself, so the listener never sees
  the drop and the publishes lost in it are never caught up; a default `socket_timeout`
  ends a quiet subscription. Which library, version and constructor does which is in
  [`backends.md`](docs/spec/backends.md#pubsubbackend-and-its-client-libraries). The
  subscription connection sets `socket_timeout=None` and no retries explicitly, whichever
  library opens it, and a stream ends when its subscription dies. Every other bus command keeps a deadline, and so does each step of
  the listener's connect: a publish without one hangs every request that writes while the
  bus is stalled, and a connect without one hangs the listener for good.
- **htmx's `queue:last` and `throttle:` lose the trailing refresh.** The queued request
  belongs to the element the `outerHTML` swap detaches; `throttle:` is leading-edge only.
  The client never relies on htmx's queue.
- **A request whose element is detached before its response arrives reports only to that
  element.** htmx fires `htmx:afterRequest` again on an attached ancestor only when the
  response's own swap detached the element, so a listener on `document` works for a plain
  refresh and hangs for a nested fragment whose container swapped meanwhile. Observe
  completion on the element itself, and test it with the nested case.
- **EventSource reports navigating away exactly like a refused stream**, and before
  `pagehide`. Anything done on `CLOSED` is deferred into a timer that dies with the page.
- **One stream per page, never per fragment.** Per-fragment streams use up the browser's
  HTTP/1.1 connections per origin and leave none for the refresh itself
  ([`backends.md`](docs/spec/backends.md#what-a-backend-does), "the limits").
- **uvicorn doesn't serve static files**, and no server test fetches a `<script src>`. Only
  a browser test notices the client script 404ing.
- **An annotated count over a relation you also filtered on counts only what survived the
  filter.** A fragment test must assert the value it shows, not that it rendered.
- **A coroutine is truthy.** An `async def` where the package calls a sync method answers
  "yes", with a `RuntimeWarning` as the only sign.
- **A debounce that restarts its timer never fires on a page that keeps changing.**
- **Closing every connection closes the caller's transaction** in a `TestCase`, and an
  in-memory SQLite database ignores the close, so this suite can't see it unaided.
- **A lock held until the bus confirms allows one operation per round trip**, which only many
  callers and a distant bus show.
