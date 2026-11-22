# The listener subscribes in batches

Status: accepted · Supersedes: — · Superseded by: — · Revisit: a bus whose output buffer limit applies to something other than one command's replies

## Context

A listener's connect, the first one and every reconnect, subscribes every topic its
worker serves before any `subscribe` returns. One `SUBSCRIBE` with all of them is the
simplest form. But the bus runs a command whole and queues all its replies before it sends
any. A pub/sub connection whose queued output passes `client-output-buffer-limit pubsub`
(32 MB hard by default, on Redis 7, Redis 8 and Valkey 8) is closed. For confirmations of
35-byte channel names, that limit falls between 479,000 and 480,000 topics, with both client
libraries. A listener past it is cut on every reconnect and never comes back. A deployment
the spec supports reaches it: one worker with 1,000 streams of up to `MAX_REFS` (200) refs
needs only 2.4 distinct topics per ref.

## Decision

The listener subscribes in `SUBSCRIBE` commands of at most `SUBSCRIBE_BATCH` (10,000)
topics. It sends each one once the bus has confirmed every topic of the one before, on a
`PubSub` that is new for each connect. The `PUBLISH_TIMEOUT` progress rule runs across all
the batches, each batch's send included.

10,000 keeps one batch's confirmations around 0.7 MB, under the soft limit (8 MB for 60 s)
too. The server spends 11–43 ms in each batch (once 123 ms), against 284–516 ms for one
`SUBSCRIBE` near the limit, and the whole connect takes no longer than with batches of 1,000.

## Alternatives

- **One `SUBSCRIBE` of every topic.** Simplest, and fine up to 479,000 topics. Past that,
  the listener of that worker is dead until the worker restarts with fewer streams.
- **A bound on a worker's topics, with a logged refusal.** It keeps one command, but it
  adds a limit users meet and a refusal path for streams that are otherwise allowed.
- **Raising the bus's limit** (`client-output-buffer-limit pubsub 0 0 0`). This is the
  operator's setting, not the package's. Managed services often don't allow it, and it
  removes the bus's protection against slow subscribers.

## Consequences

- A connect is one round trip per 10,000 topics. Its time is set by the client library
  parsing confirmations, 12–16 µs a topic, and the batching doesn't add to it.
- A `PubSub` that reconnects by itself resubscribes every channel it knows in one
  `SUBSCRIBE` (both libraries' `on_connect`), so reusing one after a drop would bring the
  limit back. The listener never reuses one.
- Batching can't spread one cost: when the subscription connection ends, the bus frees
  its subscriptions in one go and serves no one for about 1 µs a topic. That reaches
  `PUBLISH_TIMEOUT` at about 2,000,000 topics on one worker, and backends.md's limits name
  it.

## Evidence

`spike/listener-many-topics` (unmerged): redis-py 8.1.0 and valkey-py 6.2.0, asyncio,
built as backends.md requires, against Redis 7.4.7, Redis 8.4.0 and Valkey 8.1.6 with
default limits.

- **One `SUBSCRIBE`:** 479,000 topics connected 3/3 on all six pairs, in 5.8–7.2 s. At
  480,000 the bus closed the connection 3/3 on every pair, its log naming the output
  buffer limit at 33,565,048 bytes.
- **Batches of 10,000:** 1,000,000 topics connected in 12.8–15.2 s and 2,000,000 in
  25.8–30.8 s. The longest wait without a confirmation was 0.14 s.
- **The bus's own time:** `INFO commandstats` put it at 1.0–1.4 µs a topic.
- **The stall at the close:** a publisher in another process waited up to 1.02 s while
  the bus freed 1,000,000 subscriptions.
