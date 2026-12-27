# Specification

The contract of `django-htmx-live-fragments`: what a user writes, what happens when they
do, the wire format, the settings, and what a release must prove. It describes behaviour,
not internals: a refactor that keeps behaviour leaves it untouched. Each section a
decision shaped ends with a **Why:** line linking it in [`docs/decisions/`](../decisions/);
[the loop](#the-loop) lists them in the order the system runs.

| File | Covers |
|---|---|
| [fragments.md](fragments.md) | `LiveFragment`, the registry, the template tags, the one render path, the refresh view |
| [publishing.md](publishing.md) | `refresh()`, and where to call it |
| [stream.md](stream.md) | the stream view, its lifecycle, catch-up, the limits on connecting |
| [wire-format.md](wire-format.md) | refs and keys, URLs, every frame on every hop |
| [client.md](client.md) | the browser script's rules |
| [backends.md](backends.md) | the backend interface, the in-memory and pub/sub backends |
| [settings.md](settings.md) | settings, system checks, exceptions |
| [security.md](security.md) | the trust model and the attacks it must withstand |
| [recipes.md](recipes.md) | live lists, client-side widgets, htmx inside a fragment, forms, watching verify mode |
| [acceptance.md](acceptance.md) | what proves a release production-ready, and the tests it requires |

---

## The package in one paragraph

A **fragment** is part of a server-rendered page, declared as a class with a template, a
`context()`, an `allowed()` that says who may see it, and a `refresh_on()` that lists the
topics it depends on. A **topic** is a string both ends agree on, such as
`room:2:messages`. A fragment shown per object carries a **key**, such as the room's
primary key, and the page names each fragment by a **ref**: `name` or `name:key`.

When code changes data, it calls `refresh(topic)`. After the transaction commits, every
browser showing a fragment that lists the topic re-fetches it with htmx, through an
ordinary Django view that runs `allowed()` again. No HTML travels over the realtime
channel, nothing polls, and the page never reloads.

**The honest limit:** nothing is automatic. A write that doesn't call `refresh()`,
including `QuerySet.update()`, `bulk_create()` and raw SQL, refreshes nothing.

**Why:** [no push mode](../decisions/2026-11-07-no-push-mode.md), [`refresh()` is the only publishing call](../decisions/2026-11-07-refresh-is-the-only-publishing-call.md)

## What the user writes

`LiveFragment`, `refresh()`, two template tags, one `INSTALLED_APPS` entry, one URL
include and up to four settings.
Also public, for the cases that need them: `refresh(using=…)`, the two backends' dotted
paths, `PubSubBackend.client_library`, `django_live_fragments.testing.isolated_registry`,
verify mode (`version()`, `{% live_fragments_js verify=True %}`), and the browser names in [the budget](#concepts-a-user-holds-the-budget). `Backend` and
`Subscription` ([backends.md](backends.md#interface)) are documented, but a custom backend
may break in any 0.x release.

```python
# chat/topics.py — one function per topic, imported by both ends
def room_messages(room_id: int) -> str:
    return f"room:{room_id}:messages"
```

```python
# chat/fragments.py — autodiscovered, like admin.py
from functools import cached_property

from django_live_fragments import LiveFragment

from .selectors import rooms_for
from .topics import room_messages


class RoomMessages(LiveFragment):
    name = "chat.messages"  # public ID: used in templates, URLs and the wire
    template = "chat/_messages.html"  # a file, or on Django 6+ a partial ("chat/room.html#messages")
    key_type = int  # the room's pk: a key that isn't one is a 404, never a 500

    def allowed(self) -> bool:  # required; `return True` is how you say "public"
        return self.room is not None  # look the key up INSIDE what the user may already see

    def refresh_on(self) -> list[str]:
        return [room_messages(self.room.pk)]

    def context(self) -> dict:
        return {"room": self.room, "messages": self.room.messages.order_by("-created_at")[:50]}

    @cached_property
    def room(self):
        return rooms_for(self.request.user).filter(pk=self.key).first()
```

```python
# chat/services.py
from django.db import transaction
from django_live_fragments import refresh

from .models import Message
from .topics import room_messages


def post_message(room, author, text):
    with transaction.atomic():
        Message.objects.create(room=room, author=author, text=text)
        refresh(room_messages(room.pk))  # sent after commit; nothing is sent on rollback
```

```django
{# base.html: once for the whole app, in <head> #}
{% load static live_fragments %}
<script src="{% static 'htmx.min.js' %}" defer></script>
{% live_fragments_js %}

{# any page #}
{% for room in rooms %}{% live_fragment "chat.messages" key=room.pk room=room %}{% endfor %}
```

`room=room` is optional: it hands the fragment the object the view already loaded, so
first paint costs no query per room ([fragments.md](fragments.md#seeding)).

Your own htmx markup works inside a fragment's template, with one difference: some
attributes, `hx-target` and `hx-swap` among them, are not inherited across a fragment's
edge, except by boosted links and forms ([recipes.md](recipes.md#htmx-inside-a-fragment)).

```python
# settings.py — every key has a default
INSTALLED_APPS = [
    ...,
    "django_live_fragments",  # the tags, the client script, autodiscovery
]
LIVE_FRAGMENTS = {
    "BACKEND": "django_live_fragments.backends.pubsub.PubSubBackend",
    "BACKEND_URL": "valkey://localhost:6379/0",
}

# urls.py
urlpatterns = [
    ...,
    path("_live/", include("django_live_fragments.urls")),
]
```

```bash
pip install "django-htmx-live-fragments[valkey]"   # or [redis]; neither for in-memory only
```

**Requirements:** an ASGI server that closes open streams when it stops (uvicorn:
`--timeout-graceful-shutdown`); HTTP/2 between the browser and the server or its proxy
([backends.md](backends.md#what-a-backend-does), "the limits"); a supported htmx (below) on the page; templates rendered with the request
(`render(request, …)`), which the tags read as `context.request`; and a bus and database as in
[backends.md](backends.md#what-the-bus-and-the-database-must-provide): reads see committed
data, one bus per project, no eviction, no cluster mode.

In development, `runserver` is WSGI unless `daphne` is installed and listed first in
`INSTALLED_APPS`; either do that, or run uvicorn with `--reload` and serve static files
through `staticfiles_urlpatterns()`. Under WSGI the stream raises `ImproperlyConfigured`
([stream.md](stream.md#the-stream-view)). uvicorn speaks only HTTP/1.1, so under it the
tab limit of [backends.md](backends.md#what-a-backend-does) ("the limits") applies, unless
an HTTP/2 proxy is in front.

**Supported versions:** Python ≥ 3.12; Django 5.2 LTS, 6.0 and 6.1; htmx 2.0.4 and later 2.x, the
versions the client is browser-verified against. ASGI only, stated in the README's first
lines.

**Why:** [topics are plain strings](../decisions/2026-11-07-topics-are-plain-strings.md), [the "refresh" vocabulary](../decisions/2026-11-07-refresh-vocabulary.md), [htmx 2 is the floor](../decisions/2026-11-07-htmx-2-is-the-floor.md), [SSE only](../decisions/2026-11-07-sse-only.md)

### Concepts a user holds (the budget)

Every name a user must know to use or debug the package:

| Area | Concepts |
|---|---|
| Declaring | `LiveFragment`, `name`, `template`, `allowed()`, `refresh_on()`, `context()`, `self.request`, `self.key`, `key_type` |
| Writing | `refresh()`, "a topic is a string" |
| Templates | `{% live_fragment … key=… %}`, seeding (`room=room`), `{% live_fragments_js %}`, templates rendered with the request, "some htmx attributes stop at a fragment's edge" ([recipes.md](recipes.md#htmx-inside-a-fragment)) |
| Wiring | the URL include, `BACKEND`, `BACKEND_URL` |
| Rarely touched | `tag` (a fragment that is a `<tr>` or an `<li>`), `HEARTBEAT_SECONDS`, `STREAM_MAX_AGE`, the `lf:refresh` trigger (to refresh a fragment by hand), the `lf:gone` event (and the `data-lf-gone` mark it leaves when cancelled), the `data-lf-stale` attribute, verify mode (`version()`, `verify=True`), the `LF-Response` header (for debugging a proxy) |

**28 concepts**, 19 of them on the everyday path (the first four rows). A feature that would
add more than two ships as a separate package, as a WebSocket transport would.

**Why:** [the "refresh" vocabulary](../decisions/2026-11-07-refresh-vocabulary.md), [the wrapper is closed to htmx inheritance](../decisions/2026-11-07-the-wrapper-is-closed-to-htmx-inheritance.md), [verify mode](../decisions/2026-11-07-verify-mode.md), [a keyed fragment declares its key type](../decisions/2026-11-07-a-keyed-fragment-declares-its-key-type.md), [a response counts only from the refresh view](../decisions/2026-11-07-a-response-counts-only-from-the-refresh-view.md), [a fragment declares its wrapper's tag](../decisions/2026-11-07-a-fragment-declares-its-wrapper-tag.md)

### Rules the package cannot check

1. **A keyed fragment's `allowed()` must authorise `self.key`.** The browser sends the key
   on every refresh and every stream connect. Look it up inside a query already scoped to
   the user (`rooms_for(user).filter(pk=self.key)`), so an unauthorised key is simply not
   found; never `Model.objects.get(pk=self.key)` followed by a separate check. Set
   `key_type` to the primary key's type, so a key of the wrong type never reaches the
   lookup: the package can't tell that a fragment needs it until a forged key makes the
   lookup raise. A forged ref can also leave the key out. That is refused for a fragment
   that sets `key_type`; in one that doesn't, `self.key` is then `None`
   ([wire-format.md](wire-format.md#refs-and-keys)): the scoped lookup finds nothing, while
   code that parses the key itself raises.
2. **`allowed()`, `refresh_on()` and `context()` read state only through `self`**, sharing
   lookups with `cached_property`. Each may run in a different request.
3. **Every write that should be visible calls `refresh()`**, from the code that makes the
   change ([publishing.md](publishing.md#publish-where-the-change-happens)).
4. **For one user and key, `refresh_on()` returns the same topics for as long as a page
   shows the fragment.** A stream calls it only when it connects, so a topic it starts
   to list later is subscribed at the next connect at the earliest, and what was
   published to that topic in between is never caught up. What varies goes into the key,
   inside a container that re-renders the fragment under its new key: that is a new
   element, which the client subscribes and catches up from its render
   ([recipes.md](recipes.md#pattern-b-a-live-container-with-live-items)).

## The loop

Bob has room 2 open; Alice posts a message to it.

```mermaid
sequenceDiagram
    participant B as Bob's browser
    participant W as Web workers
    participant Bus as Bus (Valkey / Redis)
    participant A as Alice's request

    Note over B,W: Page render
    B->>W: GET a page that renders chat.messages, key 2
    W->>W: RoomMessages(request, key="2").allowed()
    W-->>B: the fragment's HTML inside its wrapper, or nothing if not allowed

    Note over B,Bus: Stream connect, once per page, on DOMContentLoaded
    B->>W: GET /_live/stream/?f=chat.messages:2&since=…
    W->>W: per ref, in a thread: allowed(), then refresh_on()
    W->>Bus: SUBSCRIBE to the union of topics
    W->>W: build this connection's map, topic → refs
    W-->>B: catch-up: refresh refs published since `since`, and refs skipped

    Note over A,Bus: Write
    A->>W: a request that adds a message to room 2
    W->>Bus: after commit: record the time, then PUBLISH room:2:messages

    Note over B,Bus: Fan-out, on every worker with a stream subscribed to the topic
    Bus-->>W: room:2:messages
    W-->>B: event: refresh, data: ["chat.messages:2"]
    B->>B: trigger lf:refresh, at most one in flight and one pending per ref
    B->>W: GET /_live/f/chat.messages/2/
    W->>W: allowed() again
    W-->>B: 200 + wrapper → outerHTML swap. 403 or 404 → the fragment is gone
```

**Page render.** `{% live_fragment "chat.messages" key=2 %}` builds
`RoomMessages(request, key="2")`. If `allowed()` is false it renders nothing; otherwise it
renders the template inside a wrapper whose `hx-*` attributes re-fetch it on `lf:refresh`
([fragments.md](fragments.md#one-render-path)). Every refresh response carries the same
wrapper, so those attributes survive the swap. The wrapper's `data-lf-at` is the server
time at which the request started; the smallest on the page becomes the stream's `since`.

**Stream connect.** One request for every fragment on the page, live before its first
byte: `GET /_live/stream/?f=chat.messages:2&f=orders.table&since=1761400000123`. URLs in
this spec are shown decoded: the browser sends each `:` as `%3A`, and the URL budget
counts the encoded bytes ([stream.md](stream.md#limits-on-the-connect-path)).

**Write.** `refresh("room:2:messages")` waits for the commit; then the backend records the
topic's last-published time, which catch-up reads, and publishes, in the order catch-up
relies on ([stream.md](stream.md#the-stream-view), "catch-up order").

**Fan-out.** One frame names every ref to refresh; topics never reach the browser:

```text
id: 1761400004567
event: refresh
data: ["chat.messages:2"]
```

A heartbeat every `HEARTBEAT_SECONDS` keeps the connection open and the client's last
`id` recent ([wire-format.md](wire-format.md#frames)); a stream that falls silent is
replaced ([client.md](client.md#reconnecting), "silent stream").

Why each step is this way, in the order it runs:

| Step | What it does | Decided in |
|---|---|---|
| Page render | the wrapper names a fragment and its key, never its topics | [the wire carries refs](../decisions/2026-11-07-the-wire-carries-refs.md) |
| Page render | nothing renders unless `allowed()`, which every fragment must define | [`allowed()` is required](../decisions/2026-11-07-allowed-is-required.md) |
| Page render | the class is found by name in a registry it joined by being defined | [register by subclassing](../decisions/2026-11-07-register-by-subclassing.md) |
| Page render | a key must parse as the fragment's `key_type`, or it is malformed; so is a missing one, once the fragment sets `key_type` | [a keyed fragment declares its key type](../decisions/2026-11-07-a-keyed-fragment-declares-its-key-type.md) |
| Page render | the wrapper sets its own htmx attributes and keeps them from its content | [the wrapper is closed to htmx inheritance](../decisions/2026-11-07-the-wrapper-is-closed-to-htmx-inheritance.md) |
| Page render | the wrapper is a `<div>` unless the fragment names another element | [a fragment declares its wrapper's tag](../decisions/2026-11-07-a-fragment-declares-its-wrapper-tag.md) |
| Stream connect | one server-sent-events stream per page | [SSE only](../decisions/2026-11-07-sse-only.md) |
| Stream connect | refs past the URL budget are left out, and reported on both sides | [the client keeps the stream URL short](../decisions/2026-11-07-the-client-keeps-the-stream-url-short.md) |
| Stream connect | each ref is authorised and its topics resolved now, not at render time | [subscribe on connect](../decisions/2026-11-07-subscribe-on-connect.md) |
| Stream connect | only what changed since the render is refreshed | [catch-up on connect](../decisions/2026-11-07-catch-up-on-connect.md) |
| Stream connect | a ref the stream skipped is refreshed once, so its fragment leaves the page | [skipped refs are refreshed](../decisions/2026-11-07-skipped-refs-are-refreshed.md) |
| Stream connect | a ref whose code raises is reported and retried with backoff; the other refs stay live | [a raising ref is retried with backoff](../decisions/2026-11-07-a-raising-ref-is-retried-with-backoff.md) |
| Write | `refresh(topic)` after commit, with a plain string from a function both ends import | [`refresh()` is the only publishing call](../decisions/2026-11-07-refresh-is-the-only-publishing-call.md), [topics are plain strings](../decisions/2026-11-07-topics-are-plain-strings.md) |
| Fan-out | one bus between all processes, Valkey or Redis | [one pub/sub backend](../decisions/2026-11-07-one-pubsub-backend.md) |
| Fan-out | every frame's `id` claims only what the stream can vouch for | [an id claims only what the stream can vouch for](../decisions/2026-11-07-an-id-claims-only-what-the-stream-can-vouch-for.md) |
| Fan-out | the browser gets refs and re-fetches; no HTML on the stream | [no push mode](../decisions/2026-11-07-no-push-mode.md) |
| Fan-out | at most one refresh in flight and one pending, per ref | [client-side coalescing](../decisions/2026-11-07-client-side-coalescing.md) |
| Refresh | a status counts only if the refresh view marked it with `LF-Response` | [a response counts only from the refresh view](../decisions/2026-11-07-a-response-counts-only-from-the-refresh-view.md) |
| Refresh | a failed refresh keeps its content, marked stale, and is retried until it succeeds | [a failed refresh is retried until it succeeds](../decisions/2026-11-07-a-failed-refresh-is-retried-until-it-succeeds.md) |
| Everywhere | the names: `refresh_on()`, `refresh()`, `lf:refresh`, `data-lf-*` | [the "refresh" vocabulary](../decisions/2026-11-07-refresh-vocabulary.md) |
| Everywhere | htmx 2.x makes every request and swap | [htmx 2 is the floor](../decisions/2026-11-07-htmx-2-is-the-floor.md) |
| Everywhere | verify mode checks, in any browser, that the page is as fresh as a fresh render | [verify mode](../decisions/2026-11-07-verify-mode.md) |

## Conformance

Every test that proves a rule is marked with the section it proves, written as the link to
it from `docs/spec/`:

```python
@pytest.mark.spec("stream.md#limits-on-the-connect-path")
```

A CI check fails when a marker names a section that doesn't exist and,
from 0.1.0, when a section has no marked test. A section with nothing testable is exempted
by name in the check, never silently. A decision needs no marker of its own: it is proved
through the sections it shapes. Changing a section without changing a test marked with it
is a review finding. See [acceptance.md](acceptance.md).
