# The client keeps the stream URL under 6,000 bytes, and reports what it left out

Status: accepted · Supersedes: — · Superseded by: — · Revisit: a proxy in a supported deployment with a request-line limit under 6 KB

## Context

EventSource can only `GET`, so the refs a stream subscribes to travel in its URL. With
integer keys and a short name a ref is about 25 bytes, and the ref cap (200) fits. A key is
`str(value)`, so a UUID travels as its 36-character text form, not its 16 bytes: `&f=`
(3) + `chat.messages` (13) + `%3A`, the percent-encoded `:` (3) + the UUID (36) makes a
ref about 55 bytes, and 200 refs an 11 KB URL. nginx's default `large_client_header_buffers` refuses a request
line over 8 KB with a 414 before Django sees it. The stream's loud refusal (`event:
warning` and a server log line) never runs; the client sees a refused stream and retries
it forever with backoff, and no fragment on the page is live.

## Decision

- The client builds the stream URL from the page's refs in DOM order and stops before the
  URL, `dropped=<n>` included, exceeds **6,000 bytes**, encoded. The refs that don't fit aren't subscribed.
- When it leaves refs out, it logs them with `console.error` and adds `dropped=<n>` to
  the URL. The stream view validates `dropped` in the format of `since`, ignores it
  otherwise, and includes it in the server's over-limit `WARNING` line. It changes nothing
  else.
- `MAX_REFS` (200) bounds the work per connection, on the server; it doesn't bound the
  URL.

## Alternatives

- **Lower `MAX_REFS` until the worst case fits.** With 64-character keys and long names,
  6 KB holds about 45 refs, which cuts every page with integer keys to a quarter of what
  fits.
- **A `POST` that registers the refs, then a stream that names the registration.** No URL
  limit, but a third reader of client-supplied data, state between two requests, and
  something to expire.
- **Group keys by name** (`f=board.card:1,2,3`). Shorter for lists of one fragment, but it
  only moves the limit, and changes the wire format to do it. Possible later, inside the
  same budget.
- **Log only in the browser.** No new parameter, but operators don't read their users'
  consoles, so a partially live page would go unnoticed.

## Consequences

- The stream view reads one more client-supplied value, `dropped`. It is validated and
  only logged, so a forged one can only add a false warning line.
- A page over the budget is partially live and says so on both sides, as a page over the
  ref cap is.
- With UUID keys, the budget, not the cap, is the limit: about 100 refs.

## Evidence

nginx's default request-line buffer is 8 KB; Apache's `LimitRequestLine` is 8,190 bytes.
A 6,000-byte URL leaves room for the method, the protocol and a proxy's own rewriting
under both. URLSearchParams percent-encodes `:` as `%3A`: three bytes for one.
