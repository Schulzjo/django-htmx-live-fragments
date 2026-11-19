# A refresh response counts only if the refresh view sent it

Status: accepted · Supersedes: — · Superseded by: — · Revisit: a deployment whose proxy strips response headers it doesn't know

## Context

The client acts on a refresh's status: 200 swaps, 403 and 404 remove the fragment, 5xx
marks it stale and retries. But a status can come from anything between the browser and
the view:

- a WAF, a rate limiter or an expired session at the edge can answer 403 or 404, and the
  client removes a fragment whose data still exists and is still allowed;
- a proxy that redirects to a single-sign-on page is followed by the browser, the login
  page arrives as a 200, and htmx swaps it into the fragment;
- a 401 or a 429 means "try again later", not "gone", so a rule keyed on the status
  alone needs exceptions.

## Decision

- Every response of the refresh view (200, 403 and 404) carries the header
  **`LF-Response: 1`**.
- The client acts on a status only when the header is present: a marked 200 is swapped, a
  marked 403 or 404 makes the fragment gone.
- Everything else is a failure: an unmarked response of any status, 401, 429, any other
  4xx, 5xx, a network error or a timeout. The client keeps the content, marks it
  `data-lf-stale`, and retries. An unmarked 200 is not swapped: the client cancels the
  swap in `htmx:beforeSwap`.

## Alternatives

- **Trust the status.** No new name, but a proxy's 403 deletes live content from every
  page that hits it, and a followed redirect swaps a login page into the fragment.
- **Check the body for the wrapper** instead of a header. Works for 200, but a 403 and a
  404 have no wrapper to find, and parsing every response to decide is more work than
  reading a header.
- **Echo the ref in the header** (`LF-Ref: chat.messages:2`). It would also catch a
  response for the wrong fragment, which `never_cache` already prevents, and it would copy
  a client-supplied key, possibly malformed, into a response header.
- **Remove on any 4xx.** Shorter to state, but it removes fragments on 401 and 429, which
  mean "try again later", not "gone".

## Consequences

- Removal needs the refresh view's own word for it. A misbehaving proxy can make a
  fragment stale, never make it disappear.
- A marked 403 or 404 is an answer, not an error. htmx treats every 4xx as one by
  default, so the client clears htmx's error flag for these two: an app's
  `htmx:responseError` handler and htmx's logging see failures, not gone fragments. The
  browser still logs the request's 403 or 404 itself: Chromium and WebKit print it to the
  console as an error, which a test asserting a clean console must allow.
- A proxy that strips the header makes every refresh a failure: fragments are marked
  stale and nothing is swapped. That is loud, and the safe direction; the deployment
  tests catch it.
- One concept, in the budget's "rarely touched" row: an operator debugging a proxy
  needs the header's name.
- Verify mode ends its check on an unmarked response too, as on a non-200.
- htmx acts on a response's `HX-Redirect`, `HX-Refresh`, `HX-Location` and `HX-Trigger`
  before `htmx:beforeSwap`, so those headers are honoured on an unmarked response too, as
  on every htmx request of the app. A middleware that answers an expired session with
  `HX-Redirect` sends the tab to its login page.

## Evidence

htmx follows redirects through the browser's XHR and sees only the final 200, so no
status-based rule can tell a followed login redirect from a refresh. The refresh view
never redirects, anonymous users included, so any response it didn't mark came from
somewhere else.
