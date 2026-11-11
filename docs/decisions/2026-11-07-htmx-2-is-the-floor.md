# htmx 2.0 is the floor because it is what the client is verified against

Status: accepted · Supersedes: — · Superseded by: — · Revisit: a user who can't leave htmx 1.9, or a client change that needs a 2.0-only API

## Context

The client leans on htmx for the request, the swap and the event order around them, and
the parts that matter most are browser behaviour no server test can see. A version floor
says which htmx that behaviour has been checked on.

## Decision

Require htmx 2.x. The floor is 2.0 because it is the version the client is built and
browser-verified against, not because it uses a feature 1.9 lacks. The ceiling is the next
major version: htmx 4 replaces XHR with `fetch` and renames events, and the client reads
`e.detail.xhr` and listens for `htmx:afterRequest`. Every htmx behaviour the client relies on
reads the same in the 1.9.12 and 2.0.7 sources:

- `hx-sync="this:replace"` aborts the in-flight request through `htmx:abort`;
- `htmx:afterRequest` reaches the detached source element after an `outerHTML` swap, and
  also fires for errors and aborts;
- 4xx and 5xx responses are not swapped (2.0 moved this into `config.responseHandling`,
  with the same default);
- `htmx:beforeSwap` fires on the element before a 200 is swapped, and setting
  `detail.shouldSwap = false` leaves the element in place; the response's headers are
  readable from `detail.xhr`;
- `issueAjaxRequest` drops a request for a detached element, which is why the client never
  relies on htmx's `queue:last`;
- `htmx.trigger`, `htmx.ajax` returning a promise, and `htmx.remove`.

## Alternatives

- **htmx ≥ 1.9.** It probably works, but "probably" is all reading the source shows. The
  event order the client relies on was checked in a browser on 2.0.7 only, and supporting 1.9
  means a second browser verification and a second CI axis, for a version a new
  project in 2026 is unlikely to choose.

## Consequences

The client may use 2.0-only APIs (`htmx.swap()` is the obvious one), but uses none.
A 1.9 user who tries the package is outside what is tested, not known to be broken.

## Evidence

The prototype's only 2.0-only call was `htmx.swap()`, in push mode, which
[No push mode](2026-11-07-no-push-mode.md) leaves out. A comparison of the
1.9.12 and 2.0.7 sources found no other 2.0-only API on the client's path.
