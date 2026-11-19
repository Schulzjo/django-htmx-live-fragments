# A ref that raises at connect is reported, and the client retries it with backoff

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

When a ref's `allowed()` or `refresh_on()` raises at connect, the error may be passing (a
database blip) or permanent (a bug). The server can't tell which, so the ref has to be
retried. A subscription can't grow while it is open, so the only way to subscribe the ref
is a new connect.

Meanwhile the fragment is on the page showing what it rendered, and the page's other
fragments still need their updates. The retry runs in every tab that shows the fragment,
so a fragment that always raises must not turn into constant reconnects, each running
`allowed()` and `refresh_on()` for every ref on the page.

## Decision

- The stream **stays open**, with the other refs subscribed and live.
- The raising ref is named in the catch-up `refresh` frame, or covered by the
  `refresh-all` that replaces it, like a skipped ref, so the client fetches it at once through the refresh view. A 200 brings it current; a 5xx
  marks it `data-lf-stale`, as for any failed refresh.
- The stream sends `event: warning` with `{"failed_refs": [...]}`. The client logs the
  refs with `console.error` and retries them with a handover after a random 1–10 s,
  doubled for each consecutive stream that reports failed refs, up to 5 minutes. The count
  resets when a stream opens without reporting any.
- A refresh of a failed ref that succeeds after failing shows the system has recovered:
  the client runs the handover after a random 1–10 s instead of waiting out the delay,
  without resetting the count.
- The ref isn't subscribed, so the stream's ids hold at the connect's confirmed time, as
  [A stream's id claims only what the stream can vouch for](2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md)
  requires.

## Alternatives

- **End the stream after 5 s and let EventSource reconnect.** Simple, but there is no
  backoff, since the client doesn't know why the stream ended: a fragment that always
  raises makes every tab reconnect every few seconds, and the healthy refs have no stream
  between the end and the reconnect.
- **A longer `retry:` on such a stream** (30–60 s). Fewer reconnects, but still no
  backoff, slower recovery from a passing error, and still no stream for the healthy refs
  while it waits.
- **A circuit breaker per fragment name on the server.** Per-process state, and a database
  blip that hits every fragment opens every breaker at once, delaying recovery for all.
- **Retry the ref inside the stream.** The subscription would have to grow while it is
  open, which the backend interface doesn't offer.
- **Cap the connect retries at 60 s, like a failed refresh.** As fast after an outage, but
  a fragment that always raises then costs every page a connect a minute, and each connect
  runs `allowed()` and `refresh_on()` for every ref on the page.
- **Always wait out the backoff.** Simplest, but a stream that connected while the
  database was down leaves its refs unsubscribed for up to 5 minutes after it returns,
  while their content looks current.

## Consequences

- A passing error costs the ref one fetch and one retry after 1–10 s; the other refs stay
  live throughout.
- A fragment that always raises costs each page one connect and one `ERROR` line per
  retry, slowing to one every 5 minutes, and shows a console error naming it. If its
  refresh fails too, it shows `data-lf-stale` and is also fetched once a minute, as for
  any failed refresh.
- A forged ref whose server code raises learns that it raised, which a 500 from the
  refresh view already tells.
- If the fetch fails too, the fragment keeps its old content, marked `data-lf-stale`. The
  client's retries of a failed refresh repair it: the first one that succeeds after
  recovery shows the current state, and the handover that follows within 10 s subscribes
  the ref again. A fragment whose refresh always fails, or never fails, never shortcuts its
  backoff.
- If the database returns between the connect and the client's fetch, the fetch succeeds
  without having failed, so nothing shows the recovery: the ref is current but stays
  unsubscribed until the backoff runs out, up to 5 minutes. Taking any success as the
  signal would make a fragment whose `refresh_on()` always raises, and whose refresh view
  works, reconnect every 1–10 s.

## Evidence

Traced through the alternative of ending the stream after 5 s: in those 5 s the stream
sends ids on its catch-up frame and on any live `refresh` for the other refs, so on a busy
page the id passes the window the raising ref missed, and a fragment that always raises
reconnects at the `retry:` rate forever. The design needs no new frame or client
mechanism: it uses the `warning` event the ref cap needs, and a backoff of the same
shape as the refused stream's, with its own cap.
