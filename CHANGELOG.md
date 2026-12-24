# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Entries are compiled at release time from the merged pull requests.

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

[0.1.0rc2]: https://github.com/Schulzjo/django-htmx-live-fragments/compare/v0.1.0rc1...v0.1.0rc2
[0.1.0rc1]: https://github.com/Schulzjo/django-htmx-live-fragments/releases/tag/v0.1.0rc1
