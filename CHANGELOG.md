# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Entries are compiled at release time from the merged pull requests.

## [0.1.0rc3] - 2026-12-27

The third release candidate, with what migrating a whole application to 0.1.0rc2 showed and
what a code audit found.

### Security

- **Breaking:** `allowed()` must return `True` or `False`. Any other result raises
  `ImproperlyConfigured` and shows nothing. Before, any truthy result let the user in, and an
  `async def allowed()` returns a coroutine, which is truthy: every user saw the fragment.
  Defining a fragment also raises if `allowed()`, `refresh_on()`, `context()`, `version()` or
  `key_type` is `async def`, or if `key_type` isn't callable.
  *To upgrade:* an `allowed()` that returns an object, such as `return self.room`, returns
  `self.room is not None`; one that returns the result of `and` or `or` may need `bool(…)`.
  An `async def` hook becomes a plain `def`.
  ([#129](https://github.com/Schulzjo/django-htmx-live-fragments/pull/129))

### Changed

- **Breaking:** a refresh that brings the `version()` the fragment on the page already has
  leaves that fragment in place, so what the user typed, opened or focused there stays.
  Fragments without a `version()` are replaced as before, and a refresh by hand
  (`lf:refresh`) always replaces.
  *To upgrade:* check that each `version()` changes with everything its fragment shows. What
  it leaves out now stays stale on the page, and verify mode can't see it. App code that
  cancelled such swaps itself can go.
  ([#121](https://github.com/Schulzjo/django-htmx-live-fragments/pull/121))
- **Breaking:** `refresh()` sends each topic once per commit, however often it was called in
  that transaction. On a bus that doesn't answer, a commit gives up after about 20 s, and
  logs each topic it didn't send at `ERROR`.
  *To upgrade:* a test that counts the publishes of one transaction expects one per topic.
  Code that collected topics to avoid repeated publishes can go.
  ([#120](https://github.com/Schulzjo/django-htmx-live-fragments/pull/120))
- The Cloud Run advice counts the time a stream takes to connect: a request timeout of
  1,100 s or more, or `STREAM_MAX_AGE` at 230 or less
  ([deployment](docs/deployment.md#stream_max_age-and-the-platforms-request-timeout)).
  ([#139](https://github.com/Schulzjo/django-htmx-live-fragments/pull/139))

### Fixed

- On a page that changes more often than every 50 ms, such as one with a counter or streamed
  text, an inserted fragment is subscribed and a removed one unsubscribed. Before, neither
  happened until the stream's next rotation. ([#131](https://github.com/Schulzjo/django-htmx-live-fragments/pull/131))
- The client script run twice in one page logs an error and does nothing the second time.
  Before, it opened a second stream and sent every refresh twice.
  ([#131](https://github.com/Schulzjo/django-htmx-live-fragments/pull/131))
- After Back under `hx-boost` with view transitions, a restored fragment catches up on what
  it missed. Before, it could show old content until its next publish.
  ([#137](https://github.com/Schulzjo/django-htmx-live-fragments/pull/137))
- Many streams that connect at once to a bus far away share a round trip, instead of each
  waiting for its own. Before, some were refused with a 503.
  ([#135](https://github.com/Schulzjo/django-htmx-live-fragments/pull/135))
- A connection to the bus that is lost and never finishes closing no longer keeps the worker
  from reconnecting. ([#135](https://github.com/Schulzjo/django-htmx-live-fragments/pull/135))
- A stream opened with Django's test client inside a `TestCase` leaves the test's
  transaction open. Before, on PostgreSQL, the test's next query failed.
  ([#132](https://github.com/Schulzjo/django-htmx-live-fragments/pull/132))
- `manage.py check` reports (`E002`) a `BACKEND_URL` the backend can't use and a `BACKEND`
  that isn't a backend. Before, only publishes and streams failed.
  ([#133](https://github.com/Schulzjo/django-htmx-live-fragments/pull/133))
- A stream refused with a 503 logs a `WARNING` with the reason, at most once every 10 s per
  process. ([#133](https://github.com/Schulzjo/django-htmx-live-fragments/pull/133))
- `refresh()` raises `TypeError` for a topic that isn't a `str`, with every backend. Before,
  `refresh(room.pk)` passed on `MemoryBackend`, and so in tests.
  ([#133](https://github.com/Schulzjo/django-htmx-live-fragments/pull/133))
- Type checkers accept a classmethod, a staticmethod or a class with its own `__new__` as
  `key_type`. ([#119](https://github.com/Schulzjo/django-htmx-live-fragments/pull/119))

### Documentation

- How to replace polling, for text that depends on the time and jobs that may die
  ([recipes](docs/spec/recipes.md#replacing-polling)).
  ([#123](https://github.com/Schulzjo/django-htmx-live-fragments/pull/123))
- How to offer newer data on a page without moving the rows the user works in
  ([recipes](docs/spec/recipes.md#offering-newer-data)).
  ([#124](https://github.com/Schulzjo/django-htmx-live-fragments/pull/124))
- A test that every fragment follows the topics it shows
  ([recipes](docs/spec/recipes.md#testing-that-fragments-follow-their-topics)).
  ([#125](https://github.com/Schulzjo/django-htmx-live-fragments/pull/125))
- How many streams a second a worker can connect when the bus is far away
  ([deployment](docs/deployment.md#a-bus-far-away)).
  ([#135](https://github.com/Schulzjo/django-htmx-live-fragments/pull/135))

## [0.1.0rc2] - 2026-12-24

The second release candidate, with what the first use of 0.1.0rc1 in an existing app
showed.

### Changed

- **Breaking:** a fragment that sets `key_type`, itself or in a base class, requires its key.
  Without one, the refresh view answers 404, the stream skips the fragment, and
  `{% live_fragment %}` raises `TemplateSyntaxError`. Before, `allowed()` ran with
  `self.key = None`, and code that parsed the key answered with a 500.
  *To upgrade:* a fragment used both with and without a key becomes two classes, or leaves
  `key_type` out and checks `self.key` in `allowed()`. A check for `self.key is None` in a
  fragment that sets `key_type` can go.
  ([#114](https://github.com/Schulzjo/django-htmx-live-fragments/pull/114))

### Fixed

- A boosted link or form inside a fragment swaps the page's `hx-target`, with its `hx-swap`
  and `hx-select`, like the page's other links. Before, it replaced the whole `<body>`.
  *To upgrade:* an `hx-target` repeated on such links as a workaround can go. A link that
  should replace `<body>` sets `hx-target="body"`.
  ([#112](https://github.com/Schulzjo/django-htmx-live-fragments/pull/112))

### Documentation

- What a refresh takes away from the user, such as an open confirmation or a half-made
  click, and how to lay a page out so that it doesn't
  ([recipes](docs/spec/recipes.md#forms-and-in-progress-input)).
- What a list of fragments costs in queries, and how to read once per request what the user
  may see ([recipes](docs/spec/recipes.md#pattern-b-a-live-container-with-live-items)).
- Stopping a server that has tabs open, in development and in production, under uvicorn and
  Gunicorn ([deployment](docs/deployment.md)).
  ([#113](https://github.com/Schulzjo/django-htmx-live-fragments/pull/113))

## [0.1.0rc1] - 2026-12-23

The first release candidate: fragments declared as `LiveFragment` classes, `refresh()`, the
template tags, the refresh and stream views, the htmx client, the Redis and Valkey backend,
and verify mode. The [README](README.md) shows how they fit together.

[0.1.0rc3]: https://github.com/Schulzjo/django-htmx-live-fragments/compare/v0.1.0rc2...v0.1.0rc3
[0.1.0rc2]: https://github.com/Schulzjo/django-htmx-live-fragments/compare/v0.1.0rc1...v0.1.0rc2
[0.1.0rc1]: https://github.com/Schulzjo/django-htmx-live-fragments/releases/tag/v0.1.0rc1
