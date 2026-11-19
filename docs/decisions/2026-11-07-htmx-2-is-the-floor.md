# htmx 2.0.4 is the floor because it is what the client is verified against

Status: accepted · Supersedes: — · Superseded by: — · Revisit: a user who can't leave htmx 1.9

## Context

The client leans on htmx for the request, the swap and the event order around them, and
the parts that matter most are browser behaviour no server test can see. A version floor
says which htmx that behaviour has been checked on.

## Decision

Require htmx 2.0.4 or a later 2.x. The floor is 2.0 because it is the version the client
is built and browser-verified against, and because the client removes a gone fragment
with `htmx.swap()`, which 1.9 lacks. Within 2.0 it is 2.0.4: the client calls
`htmx.process()` on a fragment before htmx's settle step initialises it, and before 2.0.4
that settle step runs a `load` trigger inside the fragment again, so lazy-loaded content
is requested twice on such a refresh. The ceiling is the next
major version: htmx 4 replaces XHR with `fetch` and renames events, and the client reads
`e.detail.xhr` and listens for `htmx:afterRequest`. Every htmx behaviour the client relies on
except that removal reads the same in the 1.9.12 and 2.0.7 sources:

- `htmx:afterRequest` reaches the detached source element after an `outerHTML` swap, and
  also fires for errors and aborts;
- 4xx and 5xx responses are not swapped (2.0 moved this into `config.responseHandling`,
  with the same default);
- `htmx:beforeSwap` fires on the element before a 200 is swapped, and setting
  `detail.shouldSwap = false` leaves the element in place; the response's headers are
  readable from `detail.xhr`;
- `issueAjaxRequest` drops a request for a detached element, which is why the client never
  relies on htmx's `queue:last`;
- `htmx.trigger`, and `htmx.ajax` returning a promise.

## Alternatives

- **htmx ≥ 1.9.** Apart from the removal of a gone fragment it probably works, but
  "probably" is all reading the source shows. The
  event order the client relies on was checked in a browser on 2.0.7 only, and supporting 1.9
  means a second browser verification and a second CI axis, for a version a new
  project in 2026 is unlikely to choose.

## Consequences

The client uses one 2.0-only API, `htmx.swap()`, for a `delete` swap that removes a gone
fragment with htmx's cleanup. A 1.9 user who tries the package is outside what is
tested, and a gone fragment fails to leave the page there.

## Evidence

The prototype's only 2.0-only call was `htmx.swap()`, in push mode, which
[No push mode](2026-11-07-no-push-mode.md) leaves out. A comparison of the
1.9.12 and 2.0.7 sources found no other 2.0-only API on the client's path. Removing a
gone fragment needs it again: in 2.0.7, `removeElement` (`htmx.remove`) only calls
`removeChild`, while the `delete` swap calls `cleanUpElement`, which fires
`htmx:beforeCleanupElement` on the element and everything inside it. The guard that keeps
the settle step from re-running a `load` trigger (`!nodeData.firstInitCompleted`) first
appears in 2.0.4; in Chromium, a fragment with an `hx-trigger="load"` element made two
lazy requests per early-processed refresh on 2.0.0 and 2.0.3, one on 2.0.4 and 2.0.11.
