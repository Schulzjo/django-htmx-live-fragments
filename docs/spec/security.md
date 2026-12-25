# Security

## Trust model

- **The browser names fragments, never topics, and topics never reach it:** the server
  translates them into refs. A ref is a request to be authorised, like a refresh URL: one
  that names an unknown fragment, carries a malformed key or fails `allowed()` is
  skipped, and the client is sent to fetch it from the refresh view
  ([stream.md](stream.md#the-stream-view)). The stream names only refs the browser sent
  itself. So a forged `?f=` list can only yield a *smaller* subscription, and a ref to
  another user's private fragment learns nothing the refresh view doesn't already answer.
- **No HTML on the realtime channel.** Content comes only from the refresh view, which runs
  `allowed()` on every request. A stale subscription leaks *that* something changed, never
  *what*.
- **Revocation** applies to content at the next refresh, which re-runs `allowed()`, and
  at the latest at the next stream rotation: the new stream skips the revoked ref, the
  client's fetch of it gets 403, and the fragment is removed. The subscription ends at the
  same rotation. Both happen within **the revocation bound**, `STREAM_MAX_AGE` + 20% +
  10 s (the randomisation, then the server's wait for the client to close the old
  stream).
- **Client-supplied data is read in exactly two places:** the stream view (`f`, `since`,
  `dropped` and the `Last-Event-ID` header) and the refresh view (`name` and `key` from
  the path).
  Each value is either validated against a format and dropped on failure, or handed to
  `allowed()` to authorise. A third reader of client-supplied data needs a decision.
  Verify mode's check is an ordinary GET of the refresh view, so it adds none.

What the package can't enforce is in [index.md](index.md#rules-the-package-cannot-check);
above all, a keyed fragment's `allowed()` must authorise `self.key`.

**Why:** [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md), [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md), [`allowed()` is required](../decisions/2026-11-07-allowed-is-required.md), [skipped refs are refreshed](../decisions/2026-11-07-skipped-refs-are-refreshed.md)

## Attacks and expected results

| Attack | Expected result | Spec |
|---|---|---|
| A forged `?f=` naming another user's fragment or key | not subscribed; the client's fetch of it gets 403, and no later frame names it | [trust model](#trust-model) |
| A refresh URL with another user's key | 403 | [fragments.md](fragments.md#the-refresh-view) |
| A malformed key (`/`, `:`, over 64 characters, empty) | the tag raises. In a refresh URL, a marked 404 from the view; a key with `/` (or `%2F`), or an empty one, doesn't match the URL pattern, so Django's URL resolver answers 404 without `LF-Response`, for a URL no rendered page can produce | [wire-format.md](wire-format.md#refs-and-keys) |
| A well-formed key of the wrong type (`abc` or `007` for `key_type = int`) | 404 from the view and skipped by the stream; never a 500 or an `ERROR` line | [wire-format.md](wire-format.md#refs-and-keys) |
| A keyed fragment's ref or refresh URL with the key left out | 404 from the view and skipped by the stream, with none of the fragment's code run, if the fragment sets `key_type`. One that doesn't gets `self.key = None`: the recommended lookup finds nothing (403, skipped), but code that parses the key itself raises: a 500 and an `ERROR` line | [wire-format.md](wire-format.md#refs-and-keys) |
| A user whose access is revoked | the fragment is removed (403 → `lf:gone`) at the next refresh, or at the next rotation if no publish comes first; subscription gone within the revocation bound | [trust model](#trust-model) |
| Seeding with an object from an unscoped query | not detectable by the package: a seeded object the user can't see renders at first paint, and the fragment's next refresh gets 403 and removes it. A test in `tests/project/` pins both; the docs show the scoped query | [fragments.md](fragments.md#seeding) |
| An anonymous request for a non-public fragment | not subscribed; 403 on refresh | [stream.md](stream.md#the-stream-view) |
| More than `MAX_REFS` refs | `event: warning`, a server log line, at most `MAX_REFS` subscribed | [stream.md](stream.md#limits-on-the-connect-path) |
| A forged or malformed `dropped` | a malformed one is ignored; a well-formed one adds only a false number to a warning line | [stream.md](stream.md#limits-on-the-connect-path) |
| An element named `currentScript` injected through the host app's HTML (DOM clobbering) | the client logs and opens no stream. Live updates stop on that page, and no request goes to a URL the element names | [client.md](client.md#subscribing) |
| A fragment whose `allowed()` is written wrong: `async def`, or a result that isn't `True` or `False` | nothing is shown or subscribed: defining the class raises, or each call does | [fragments.md](fragments.md#livefragment) |
| Opening many streams from one session or IP | no limit in the package; a per-IP limit at the proxy | [below](#a-limit-on-concurrent-streams) |

Before the first release candidate, a one-page threat model in `docs/threat-model.md`
states what a forged ref, a stolen session, a revoked user and a crafted key can each
achieve, and is reviewed by someone who did not write the stream or the refresh view.

## A limit on concurrent streams

The package doesn't limit the number of streams. The ref cap bounds the work *per
connection*, but one user or IP can open any *number* of connections, each running
`allowed()` for up to `MAX_REFS` refs.

The deployment docs describe a per-IP connection limit at the proxy (nginx `limit_conn`,
Caddy rate-limit), and the load test records what 50 concurrent streams from one session
cost ([acceptance.md](acceptance.md#capacity-and-endurance)). If that cost is significant,
a limit in the package becomes a decision.
