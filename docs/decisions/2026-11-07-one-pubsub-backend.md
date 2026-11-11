# Two backends: in-memory, and one `PubSubBackend` for Valkey or Redis

Status: accepted · Supersedes: — · Superseded by: — · Revisit: the two client libraries' APIs diverge

## Context

One process needs no bus; more than one needs pub/sub between workers. Valkey and Redis
speak the same protocol, and `valkey-py` is a fork of `redis-py` with the same API. Many
Django projects already depend on `redis-py`.

## Decision

`MemoryBackend` (the default, one process) and `PubSubBackend`, one module named for what it
does rather than for a product. It works with `valkey-py` or `redis-py`, whichever is
installed (`[valkey]` and `[redis]` extras), and accepts `valkey://`, `valkeys://`,
`redis://` and `rediss://` URLs. The docs and the default URL lead with Valkey. CI runs
against Valkey and Redis servers, with both clients.

## Alternatives

- **One backend per client library** (`valkey_pubsub`, `redis_pubsub`). Two modules that
  differ only in an import.
- **`redis-py` only, documented as working with Valkey.** Simpler, and what most projects
  have installed, but it makes the package's own default depend on a product whose server
  moved to RSAL/SSPL in 2024 (AGPLv3 added with Redis 8).
- **`valkey-py` only.** Forces a second client into projects that already have `redis-py`.

## Consequences

- About 10 lines of client selection, and bus tests that run once per client library.
- The libraries' default `socket_timeout` differs by library, version and constructor
  (`redis-py` 8: 5 s; `valkey-py` 6: 5 s from `from_url`, `None` otherwise), so every
  long-lived connection sets it explicitly.

## Evidence

The package uses only `PUBLISH`, `SUBSCRIBE`/`UNSUBSCRIBE`, `PING`, `SET … EX` and `MGET`,
sending the publisher's commands in one pipeline: the oldest and most stable part of the
protocol, which is the last thing the two servers would diverge on. Both client libraries
are MIT-licensed; the licensing question concerns the Redis *server*.
