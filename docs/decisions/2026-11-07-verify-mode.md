# Verify mode: the oracle ships with the package

Status: accepted · Supersedes: — · Superseded by: — · Revisit: a false report traced to the check itself, or apps that need the report as an event rather than a console line

## Context

The package makes one promise: once the system is healthy and a page is visible, every
fragment on it shows the current state within T. Measuring it needs an oracle that
knows what a fresh render would show. A test harness can be one, because it owns the browser and the
fragments, but the release criteria (a field trial, and two deployments for 1.0) need it
in real projects in production, and the maintainer has no way to learn who runs the
package. Telemetry that phones home is not
acceptable in a library.

## Decision

Ship the oracle as an opt-in **verify mode**.

- A fragment may define `version() -> str | None`: a string that changes whenever the data
  it shows changes. The one render path emits it as `data-lf-version` on the wrapper.
- `{% live_fragments_js verify=True %}` switches verify mode on. It is a tag argument, not
  a setting, so it can be switched per base template or per user, and adds no key to
  `LIVE_FRAGMENTS`.
- While the tab is visible, the client checks the fragments the open stream subscribes
  in turn, one every 60 s: it fetches the refresh URL outside htmx, compares the response's version with the page's, and if
  they differ, looks again after T, once the stream has sent an id more than `CATCH_UP_MARGIN` (5 s) later than the check's render. A fragment
  still on the old version then, with no refresh of it under way or failing, is reported
  with `console.error`. An open stream is not enough: it stays open through a bus outage,
  and only its ids say what it delivered.

The same check is the oracle in CI, in the soak test and in production. Release criteria
count only deployments whose results the maintainer can see: their own, or ones whose
operators report them.

## Alternatives

- **Compare the HTML.** No API needed, but Django masks the CSRF token differently on
  every render, and relative times change by themselves, so every check would differ.
- **A marker element in the template** instead of `version()`. No Python API, but the
  client would have to tell a fragment's marker from its nested fragments' markers.
- **An `lf:missed` event, or a report endpoint.** An event is a third new concept, over
  the budget's limit of two. An endpoint is a third reader of client-supplied data. A
  console line reaches the error tracking most apps already run.
- **Check a random fragment each time.** No state to keep, but on a page with n
  fragments a stale one is found after about n minutes on average, with no upper bound,
  so no test can say when the report comes.
- **Keep the oracle in the test harness.** Then no production run measures the promise,
  and the field trial counts complaints, which users rarely send for a stale page.
- **Telemetry.** Rejected: a library doesn't report on its users.

## Consequences

- Two concepts, `version()` and `verify=True`, both off the everyday path.
- One extra render per verifying tab per minute. Verify mode is off unless asked for.
- A stale fragment is found within n × 60 s, plus one wait for the stream's ids to pass the
  fetch, on a page with n fragments to check,
  so the check is slow on a page with many.
- The check finds writes that don't call `refresh()` as readily as package bugs. A report
  needs triage, and the console line says so; for users, finding their own missing
  `refresh()` calls is the feature.
- Counting the checks and collecting the reports stay with the app, which a recipe shows: the
  package has no endpoint for either.
- The check uses plain `fetch()`, which skips htmx's request hooks (`htmx:configRequest`,
  `hx-headers`). An app that authorises GETs through them gets a non-200, which ends the
  check without a report: no false alarm, but no check either.
- A fragment the stream doesn't subscribe (left out of the URL, dropped over the ref cap,
  or reported as failed or skipped) is never checked: it would be reported for publishes it can't receive.
- The client also uses `version()` to keep a fragment that hasn't changed. A version that leaves
  something out is therefore invisible to the check and stale on the page.
