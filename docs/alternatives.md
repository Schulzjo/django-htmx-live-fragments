# Alternatives

Several packages and techniques put live updates into a Django app. They solve overlapping
but different problems, and most of the differences below are design choices, not
quality. This page helps you pick by what you need.

They fall into three kinds, by how tightly they are tied to a front end:

- **htmx-specific:** built to drive htmx, and of no use without it.
- **General-purpose:** they move events or messages from the server to the browser and
  leave the browser side to you. They work with htmx, and equally with plain JavaScript or
  any other front end.
- **Own client:** a component framework or front-end library with its own JavaScript and
  template attributes, used instead of htmx.

Facts come from each package's PyPI page, README, documentation and source as of
2026-12-19. Packages change:
check the current docs before you decide, and open an issue if something here is wrong.

## Start with what you need

| If you need… | Look at |
|---|---|
| Server-rendered HTML that refreshes in every open browser, with per-user access checks, in an htmx app | this package, [djhtmx](#djhtmx) |
| A raw push channel (JSON events, notifications, progress) and your own front-end code | [django-eventstream](#django-eventstream), [djrealtime](#djrealtime) |
| Two-way communication: chat input, presence, games, collaborative editing | [Django Channels](#django-channels), [django-asgi-realtime](#django-asgi-realtime) |
| A Python-only reactive UI without writing JavaScript | [django-liveview](#django-liveview), [djust](#djust), [djhtmx](#djhtmx), [django-unicorn](#django-unicorn) |
| A different hypermedia front end, with SSE as the normal response type | [Datastar](#datastar) |
| To react to database changes in Python, including bulk writes and raw SQL | [django-pgpubsub](#complements-not-alternatives), which doesn't reach browsers by itself |
| Updates in other users' browsers that follow model saves without calling anything | none of the packages here: [djhtmx](#djhtmx) re-renders only the acting user's components on a save, and the others need a call (this package deliberately does too) |
| Something that runs under WSGI | a [standalone real-time server](#standalone-real-time-servers), or [django-eventstream behind a GRIP proxy](#django-eventstream); consider [polling](#do-you-need-a-package-at-all) |
| Updates every few seconds, nothing more | [polling](#do-you-need-a-package-at-all) |

## Do you need a package at all?

Maybe not. The maintainers of turbo-django, a now-archived package for the same job with
Hotwire, wrote in its README that integrating such a front end with Django is "so easy
that you are probably better served by writing a little bit of Python in your code than
using a full-blown library that adds another level of abstraction". That holds for a lot of
projects, and it applies to this package too.

Without a package, you can do it with:

- **Polling** (`hx-trigger="every 5s"`) when a few seconds of delay is fine. No new
  dependency, no ASGI, and it works on any host. Its cost is the delay and the requests
  sent while nothing changed.
- **One async view and htmx's SSE extension** for a single live element, such as one
  table in one process: a short view that streams `text/event-stream`, and the extension
  swaps the events' HTML. If you already run Channels, htmx's `ws` extension does the same
  over a WebSocket.

A package starts to pay off when the code you'd write is not the hard part, but what
surrounds it. These failures tend to pass in development and show up later, in a browser
or under load:

- **Publishing before the transaction commits**, so a browser re-fetches data that isn't
  visible yet, intermittently.
- **More than one process**, which needs a bus between them, and a reconnect that has to
  find out what it missed.
- **Per-user access** on every update, not only on first load.
- **Browser connection limits.** Over HTTP/1.1 a browser allows about six connections per
  origin, so one stream per live element can leave none for the requests the page makes.
- **Shutdowns and deploys** that drop every open stream at once and bring them all back
  together.

If none of these applies to you now, start without a package. If one or two do, a package
that handles them is cheaper than your own code, but costs an extra dependency and its own
concepts to learn. Check each package's docs for the ones you need: the tables below
compare design and requirements, and don't rate packages on these points.

## At a glance

| | Front end | Transport | What travels to the browser | Who may see what | Needs beyond Django | Changes are noticed by | Last release (as of 2026-12-19) |
|---|---|---|---|---|---|---|---|
| **This package** | htmx 2 only | SSE | Fragment refs (name and key); the HTML is fetched over plain HTTP | `allowed()` per fragment, re-run on every refresh | ASGI, HTTP/2 to the browser; Valkey or Redis for more than one process | Your `refresh(topic)` call, after commit | 0.1.0.dev0, 2026-12 |
| [djhtmx](https://pypi.org/project/djhtmx/) | htmx only | htmx requests, plus SSE or a Channels WebSocket | Component HTML | Your component code | Redis (component state), Channels; Python 3.13+ | `post_save` and `pre_delete` within the acting request; your `emit_sse_event()` call for other sessions | 1.8.0, 2026-12 |
| [django-sse4htmx](https://pypi.org/project/django-sse4htmx/) | htmx only | SSE, through django-eventstream | HTML, rendered once when sent | django-eventstream's | django-eventstream's | Your sender call | 0.1.1, 2025-01 |
| [django-htmx-live-trigger](https://pypi.org/project/django-htmx-live-trigger/) | htmx only | WebSocket, through Channels | Event names that trigger htmx requests | The README documents none; the group name comes from the URL | Channels, Daphne and Redis (`channels-redis`, `django-redis`), all required dependencies | Your `trigger()` call | 0.6, 2025-01 |
| [Django Channels](https://pypi.org/project/channels/) | any | WebSocket (and long-lived HTTP) | Whatever you send | Your consumer code | ASGI; a channel layer, usually Redis, for more than one process | Your code | 4.3.2, 2025-11 |
| [django-eventstream](https://pypi.org/project/django-eventstream/) | any | SSE | JSON events you define | Channel manager (`can_read_channel`) | ASGI (docs use Daphne); Redis or a GRIP proxy for more than one process | Your `send_event()` call | 5.3.4, 2026-05 |
| [djrealtime](https://pypi.org/project/djrealtime/) | any | SSE | JSON events, at most 8 kB, as DOM events | Events are scoped to a user, or global | PostgreSQL 14+, psycopg 3, a migration, ASGI | Your `publish()` call | 1.1.2, 2026-04 |
| [django-asgi-realtime](https://pypi.org/project/django-asgi-realtime/) | any | WebSocket | Whatever you send | Topic authorization | Django 6.1+; in-memory, SQLite, database, PostgreSQL or Redis pub/sub | Your code | 1.2.0, 2026-12 |
| [django-liveview](https://pypi.org/project/django-liveview/) | own client | WebSocket | HTML | Your handler code | Channels and Redis, or django-asgi-realtime | Your handlers and broadcasts | 3.0.1, 2026-12 |
| [djust](https://pypi.org/project/djust/) | own client | WebSocket, with an HTTP fallback | DOM patches computed on the server | Your view code | Channels (an in-memory layer in the quick start; Redis in its deployment guide); Rust extension; Django below 6 | Your handlers | 1.3.7, 2026-12 |
| [Datastar](https://pypi.org/project/datastar-py/) (Python SDK) | own client | SSE responses | HTML elements and signal updates | Your code | The SDK only formats responses; any fan-out between processes is yours | Your code | 1.0.3, 2026-09 |
| [django-unicorn](https://pypi.org/project/django-unicorn/) | own client | AJAX | HTML | Your component code | Django's cache | The user's actions, or polling | 0.67.0, 2026-03 |

"Needs beyond Django" lists what a production deployment with several processes needs, not
what a demo needs. "any" means the package delivers events or messages and the page's
JavaScript decides what to do with them: htmx can be that JavaScript, and several of
these packages' own examples use it.

## The packages

### htmx-specific

#### This package

Declares fragments (a template, a `context()`, an `allowed()`, a `refresh_on()` that lists
topics) and re-fetches them through an ordinary Django view when `refresh(topic)` is
called. Because every update is that view, the access check is the same code as on first
load, and no HTML passes over the stream.

- **Costs:**
  - Nothing is automatic, including `QuerySet.update()`, `bulk_create()` and raw SQL.
  - It is ASGI-only and needs HTTP/2 to the browser.
  - It targets htmx 2 only.
  - It is a pre-release, written with an AI coding agent and not yet reviewed by an
    independent human (see the [README](../README.md#how-it-was-built)).
  - A user whose access you revoke loses a fragment at its next refresh, but their open
    stream keeps signalling when (not what) it changes until it rotates, up to 1,090 s by
    default (see the [threat model](threat-model.md#a-revoked-user)).
- **Supports:** Python 3.12+, Django 5.2 to 6.1. SSE only, by
  [decision](decisions/2026-11-07-sse-only.md).

#### djhtmx

A component framework for htmx: component state lives in Redis, handlers change it, and
the component re-renders. Components can subscribe to model changes, which `post_save` and
`pre_delete` fire within the request that makes the change: they re-render the acting
user's own components, and, as here, bulk writes are invisible. Other sessions learn of a
change from an SSE event you emit with `emit_sse_event()`, which djhtmx routes through
Redis and answers with each subscriber's re-rendered components. It covers much more than
live refresh, which is a plus if you want the rest and more to learn if you don't. It
needs Python 3.13+, Redis and Channels.

#### django-sse4htmx

A thin layer over django-eventstream that renders a template or partial and sends the
HTML, for htmx's SSE extension to swap in. The README notes that the request and the
usual template context are absent where the HTML is rendered, so one rendering goes to
every subscriber of the channel. Its two releases came out on one day in January 2025, and
its README lists tests as still to do.

#### django-htmx-live-trigger

Fires htmx events from the server over a Channels WebSocket, so elements with
`hx-trigger="…from:body"` fetch themselves. A small package for the same idea as this one
(the event carries no HTML), built on Channels, with no documented access control and a
last release in January 2025.

### General-purpose

#### Django Channels

The general-purpose answer: WebSockets and other long-lived protocols for Django, mature
and widely used. It gives you the transport and a channel layer, and everything above
that (what to send, who may receive it, how the browser applies it) is yours to write.
Choose it for two-way traffic or when you want full control. For "refresh this part of the
page" it is more code than the packages built for that.

#### django-eventstream

Server-sent events for Django, with channels, per-channel permissions, and optional
database-backed storage so a reconnecting client can catch up (events are kept 24 hours).
It sends data, not page structure: you decide what an event means and write the browser
code. `channel_permission_changed()` disconnects a user who lost access to a channel.
Without Redis or a GRIP proxy such as Pushpin, `send_event` works only inside the
server process that holds the connections. A GRIP proxy is also what makes WSGI possible.

#### djrealtime

SSE over PostgreSQL `LISTEN`/`NOTIFY`, so there is no Redis and no extra process.
Events are stored in the database for replay and visible in the admin. Events are
JSON in the browser's DOM event system; it does not render fragments. A good fit when you
already run PostgreSQL and want notifications without more infrastructure. It needs
PostgreSQL specifically.

#### django-asgi-realtime

WebSockets without Channels or Daphne: views in `urls.py`, your normal middleware and
authentication, pub/sub and presence, running on any ASGI server. It is a transport; what
you send is up to you. It requires Django 6.1 or later, and its first release was in
December 2026.

#### Standalone real-time servers

Centrifugo, Mercure, Pushpin, or a hosted service such as Ably or Pusher, run outside
Django: they hold the browsers' connections, and your app publishes to them over HTTP.
That is how a WSGI app pushes without changing its server. Your app still decides who may
subscribe, through tokens it signs or, with Pushpin, by answering the connecting request.
The cost is one more service to deploy or pay for, and the browser side is yours, as with
the other packages in this group.

### Own client

#### django-liveview

A framework, in the manner of Phoenix LiveView, where Python handlers update the page
over a WebSocket. It brings its own client attributes (`data-liveview-*`), not htmx, and
takes a larger share of how you build pages. From 3.0 it runs on Channels or, with
Django 6.1+, on django-asgi-realtime.

#### djust

Phoenix LiveView-style views in Python, updated over a WebSocket: the server renders,
a Rust virtual DOM computes the patch, and a client of its own (about 80 kB gzipped)
applies it. It
handles clicks and forms as well as server-initiated updates, so it covers far more than
this package. In exchange it takes over how pages are built, needs Channels and a Rust
extension, and its dependencies pin Django below 6.

#### Datastar

Not a Django package: a front-end library, used instead of htmx, in which a response is an
SSE stream that can patch any number of elements and signals. `datastar-py` provides the
Django-side helpers for such responses. Moving to it means replacing htmx throughout, and
anything that goes to other users' browsers (who may receive what, fan-out between
processes) is your own code.

#### django-unicorn

Reactive components that talk to the server over AJAX when the user acts, or by polling.
It has no push mechanism in its README. Pick it for interactive widgets, not for showing
other people's changes.

### Stopped

Packages that you will find and that have stopped: django-sockpuppet (last release 2021),
django-reactor (2023), turbo-django (archived; last release December 2023),
django-turbo-response (2023), django-live-templates (2019).

## Complements, not alternatives

These don't deliver anything to a browser, but you may use them next to a package above.

- **[django-pgpubsub](https://pypi.org/project/django-pgpubsub/):** PostgreSQL
  `LISTEN`/`NOTIFY` as a task framework, with database triggers through django-pgtrigger.
  Triggers see writes that Django's signals don't (`QuerySet.update()`, `bulk_create()`,
  raw SQL), but its callbacks are server-side Python and it needs PostgreSQL. A callback
  could call `refresh()`; that combination is untested here.
- **Template helpers:** [django-template-partials](https://pypi.org/project/django-template-partials/)
  and [django-render-block](https://pypi.org/project/django-render-block/) render one named
  piece of a template, and Django 6 has partials built in. They answer "how do I render
  just this part", not "when". [django-xinclude](https://pypi.org/project/django-xinclude/)
  (two releases, on one day in 2024) caches fragments loaded with htmx.

## Where this package is the wrong choice

- You run WSGI only, or your platform cannot hold a connection open for minutes.
- You can't put HTTP/2 between the browser and your server or its proxy.
- The browser must send data over the live connection, not just receive.
- Your front end isn't htmx 2, or you want a reactive component framework.
- You want writes to refresh pages without a call in each place.
- You're on Python before 3.12 or a Django outside 5.2 to 6.1.
- You need a package with a track record. This one is new.
