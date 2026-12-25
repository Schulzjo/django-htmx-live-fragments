# `refresh()` is the only publishing call, always deferred to commit with `robust=True`

Status: accepted · Supersedes: — · Superseded by: — · Revisit: an app whose progress a timed refresh doesn't serve

## Context

A publish that fires before its transaction commits sends browsers to re-fetch data that
isn't visible yet; they render the old state and are never told again, and the race fails
intermittently rather than visibly. A publish that raises after the commit turns a
successful write into a 500.

## Decision

`refresh(topic)` is the whole publishing API. It always goes through
`transaction.on_commit(…, robust=True)`, which runs immediately when no transaction is open,
so it also covers scripts, webhooks and tasks. The package ships **no signal receivers and
no model hooks**: publishing is always an explicit call in the code that makes the change.
Automatic reactivity to ORM writes is a non-goal. An explicit call is the only kind of
publish whose coverage can be read off the code; a hook covers most writes and says nothing
about the rest, so it looks like it works until the one write it can't see.

A topic is sent once per commit, however often it was refreshed: code that publishes where it
writes calls `refresh()` once per row, and an import of 500 rows would send 500 equal
messages, each waiting out its deadline on a stalled bus.

## Alternatives

- **Two functions, an immediate `publish()` and a deferred `publish_after_commit()`.** The
  unsafe one has the shorter name, and the deferred one already runs immediately when no
  transaction is open, which covers nearly every use of the immediate one. What is left is
  state kept outside the database and written during an open transaction, such as a job's
  progress. A timed refresh shows that, and an immediate publish can still be added without
  breaking anything.
- **A helper that publishes from `post_save`/`post_delete`.** A second publishing mechanism
  with its own vocabulary, whose documentation is mostly the writes it can't see
  (`QuerySet.update()`, `bulk_create()`, raw SQL, fast-path cascade deletes). Used next to
  service code, it publishes twice. The signal pattern stays a documented recipe for writes
  from code you don't control.
- **`on_commit` without `robust=True`.** A bus outage becomes a 500 on writes that
  succeeded.

## Consequences

- A bus outage is followed by a refresh-all on every page, once the listeners reconnect.
- A publish lost only on the publisher's side leaves pages stale until that topic is
  published again; the `ERROR` log line is how an operator sees it.
- A write that doesn't call `refresh()` refreshes nothing. That is the package's honest
  limit, applied to the API; the test project keeps a `QuerySet.update()` write that
  refreshes nothing, with a test that pins it.

## Evidence

- Django holds `on_commit` callbacks until the outermost transaction commits, discards them
  on rollback, and runs them at once in autocommit, so one function covers every caller.
- pytest-django's default `django_db` wraps each test in a transaction that never commits,
  so `on_commit` callbacks never run and a naive publish test passes for the wrong reason.
  That happened in a prototype; the remedy is `django_capture_on_commit_callbacks` plus a
  `transaction=True` test asserting that a rollback publishes nothing.
