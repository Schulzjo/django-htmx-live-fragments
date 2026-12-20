# The idle-stream memory target is 100 KB

Status: accepted · Supersedes: — · Superseded by: — · Revisit: the connect work moves off the request's thread, or Django's ASGI handler stops keeping a thread for a streaming response

## Context

The capacity row "1,000 idle streams on one worker" set memory under 50 KB per stream, its
idle thread included, as a proposed target. The reference runner (GitHub's ubuntu-latest,
x86_64, 4 cores) measured 79.9 and 81.0 KB. Every other target of the row was met.

**This target was moved after it was measured.** A target chosen after the measurement
proves nothing on its own, so the move rests on a measurement of what the memory is made
of, not on the number the row produced.

That measurement ran on the reference runner and on aarch64 Linux. Each scenario held 1,000
idle connections on one fresh uvicorn process, read from `/proc` as the capacity row reads
it. Thread stacks were told from heap by each thread's stack pointer. Medians of three
runs, in KB per connection, on the reference runner:

| Scenario | KB | Stack / heap |
|---|---|---|
| A raw ASGI app under uvicorn: a connection, no Django, no thread | 10.4 | 0 / 10.4 |
| The same, plus one idle one-thread executor per connection | 34.9 | 12.0 / 22.9 |
| Django's ASGI handler and an async streaming view, no middleware | 51.1 | 16.0 / 35.1 |
| The same, with the session, auth and messages middleware | 57.8 | 20.0 / 37.8 |
| The package's stream (the capacity row) | 81.2 | 20.0 / 61.2 |
| The package's stream, its connect work on a shared thread (`thread_sensitive=False`) | 63.5 | 20.1 / 43.4 |

On aarch64 the layers below the package measured the same, within 0.1 KB. The package's
stream measured 93.7 KB there, the extra 12 KB being stack its connect work touches.
`MALLOC_ARENA_MAX=2` changed nothing on either machine.

Django and uvicorn alone cost 51–58 KB per idle connection, mostly the thread Django's ASGI
handler keeps until a streaming response ends (`backends.md`, "What a backend does").
No stream served through that handler meets 50 KB, whatever the package does. The largest
saving found, running the connect work on a shared thread, still leaves 63.5 KB.

## Decision

The target is memory under **100 KB** per idle stream, its thread included. It is a hard
target on Linux, the reference system: a stream that costs more fails the row. Elsewhere,
where pages and allocators differ, the number is only reported.

## Alternatives

- **Keep 50 KB and record the row as not met.** It keeps a target no design served by
  Django's ASGI handler can meet. The row would then say nothing about the package's own
  cost, and a regression would go unnoticed.
- **A target near the measurement, such as 85 KB.** Single runs vary by up to 10 KB with
  the allocator's state at the moment of reading, so it would fail on noise.
- **Run the connect work on a shared thread first, then set the target.** That saves about
  18 KB per stream on the reference runner. But `allowed()` and `refresh_on()` are user
  code, and anything that reads a thread-local set by middleware would stop working there;
  connect bursts would also queue behind the few shared threads. Left for after 0.1.0.

## Consequences

- The row is met on the reference runner (81 KB) with 19 KB of headroom; aarch64 (93.7 KB)
  meets it too.
- A change that adds about 20 KB per idle stream fails the row.
- The deployment docs give the measured figure for sizing, not "tens of KB".
