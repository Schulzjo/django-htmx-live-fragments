# A stream's id claims only what the stream can vouch for

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

An SSE `id` is what a client resumes from: after a drop, a refusal or a rotation, the next
connect sends the last id as `since`, and catch-up refreshes only the refs published after
it. So an id is a claim: "this stream has delivered everything published before this
moment". A claim that runs ahead of what was delivered loses publishes for good.

Two things can make the current time claim too much. A worker's bus connection can stall
without closing, so publishes stop arriving while heartbeats go on. And a ref whose
`allowed()` or `refresh_on()` raised at connect is on the page but not subscribed, so
publishes to its topics never reach the stream at all.

The ids must also advance on a quiet page, through heartbeats. Otherwise a page with no
publish for longer than `LAST_PUBLISHED_TTL` resumes from an id the bus no longer covers,
and every rotation of it becomes a `refresh-all`.

## Decision

An id claims that everything published before it, to the topics of every ref the stream
didn't skip, has reached the browser, live or through catch-up. A skipped ref is outside
the claim: the catch-up frame, or the `refresh-all` that replaces it, sends the client to
fetch it, and the fetch removes it, or swaps it in and a handover then resumes from that
fetch. So an id is never later than what the stream can vouch for:

- **The first frame** precedes the warning and catch-up frames, so its id is the connect's
  own `since` (`0` when that is missing or malformed): until the catch-up frame arrives,
  the browser has nothing newer.
- **While every such ref is subscribed**, every later id, heartbeats included, is the worker's
  **confirmed time**: the moment the listener sent the last `PING` the bus answered. The
  bus handles commands one at a time, so every publish it handled before that `PING` was
  written to the subscription connection before the reply. A stream takes a new value
  only while its queue is empty, so an id never covers a topic that reached the listener
  and still waits in the queue behind the frame. While the bus doesn't answer,
  the confirmed time stops, and so do the ids of every stream on that worker.
- **While a ref is unsubscribed because its code raised at connect**, every later frame
  repeats the **connect's confirmed time**. The catch-up frame, or the `refresh-all`
  that replaces it, sends the client to fetch that ref at once, and the fetch reads the
  database after that moment, so the next connect's catch-up, from that id, covers
  every publish the fetched content doesn't show.

`Backend.confirmed_time()` provides the confirmed time. `MemoryBackend` has no bus to lose,
so its confirmed time is the current time.

## Alternatives

- **The current time.** Simple, and right while the bus answers and every ref is
  subscribed. When one worker's bus connection stalls without closing, its heartbeats keep
  claiming deliveries that never happen; a stream that drops during the stall reconnects
  elsewhere, resumes from after the stall began, and misses what was published in it. A
  publish to a raising ref's topics is missed the same way.
- **The time of the last publish the stream delivered.** Never claims too much, but it
  doesn't advance on a quiet page, which then turns every rotation into a `refresh-all`
  once `LAST_PUBLISHED_TTL` has passed.
- **Rely on the last bus gap.** The stalled listener records a gap only once it has
  reconnected, which can be after the dropped stream has already reconnected on another
  worker, resumed from after the stall began, and missed what was published in it.
- **Hold a raising stream's id at the connect's `since` instead of its confirmed time.**
  Correct even if the client's fetch fails, but `since` never advances while the ref keeps
  raising: after `LAST_PUBLISHED_TTL`, every retry is a `refresh-all` of the whole page.

## Consequences

- A stream that drops during a stall on its worker catches up from before the stall,
  whenever it reconnects. The stalled listener still records a gap when it reconnects,
  because it can't tell a stall from an outage, so one worker's stall also sends
  `refresh-all` to every connect across the project whose `since`, less
  `CATCH_UP_MARGIN`, is before the gap.
- On a healthy worker an id lags the clock by up to the liveness interval (10 s). A lag
  costs at most extra refreshes on the next connect, never a missed one.
- A held id makes the next connect's catch-up repeat refreshes for the other refs published
  while it was held: extra renders, never missed ones. The client replaces a stream with a
  failed ref within 5 minutes, well inside `LAST_PUBLISHED_TTL`, so a held id never forces
  a `refresh-all`.
- If the client's fetch of the raising ref fails too, the held id doesn't reach back before
  the fragment's content. The client's retries of a failed refresh repair it.
- Every backend must say what it has confirmed, which is why `confirmed_time()` is part of
  the backend interface.

## Evidence

Valkey and Redis execute commands one at a time and write a subscriber's messages to its
connection in the order they were handled, so a `PONG` on the subscription connection
follows every message published before the `PING` was handled. The liveness check already
sends that `PING` every 10 s, so the confirmed time costs no extra command.
