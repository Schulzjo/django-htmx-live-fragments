# django-htmx-live-fragments

Server-rendered Django fragments that refresh live when your data changes.

> **Status: pre-release.** The API below may still change until 0.1.0.

**ASGI only.** The package holds one long-lived connection per open page, which needs an
async server (uvicorn, Daphne, Hypercorn, Granian). Under WSGI, every open tab would hold a
whole worker.

## What it does

You declare a **fragment**: a piece of a page with a template, a `context()`, an `allowed()`
that says who may see it, and a `refresh_on()` that lists the topics it depends on. A
**topic** is a string both ends agree on, like `room:2:messages`. When your code changes
data, it calls `refresh(topic)`. After the transaction commits, every browser showing a
fragment that lists that topic re-fetches it through an ordinary Django view that runs
`allowed()` again.

No HTML travels over the realtime channel, there's no polling, and the page never reloads.
Every update goes through the same authorisation as the first page load, because it is the
same code.

A browser that was away, such as a laptop that slept, catches up when it reconnects: it
re-fetches the fragments whose topics were refreshed in the meantime. When the server can't
tell which those are, for example after more than an hour, it re-fetches all of them.

## Do you need this?

Maybe not. If a few seconds of delay is fine, htmx's polling (`hx-trigger="every 5s"`) is
simpler. For a single live element in one process, a short async view and htmx's SSE
extension will do.

The package is for what tends to go wrong after that:

- **Transactions:** a browser told of a change before the commit re-fetches the old data.
- **Missed updates:** whatever changes while a browser is disconnected has to reach it later.
- **Access:** a user's permissions can change while the page is open, so every update has to
  check them, not only the first load.
- **Several processes:** a queue in memory reaches only the browsers connected to its own
  process. That is what Valkey or Redis is for here. A site that is really one process
  needs neither, but a background worker that calls `refresh()` is a second process.
- **Deploys:** a restart drops every open stream at once, and they shouldn't all come back
  in the same second.

[Alternatives](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/alternatives.md)
compares the other packages, and doing it without one.

## Quick start

```bash
pip install "django-htmx-live-fragments[valkey]"   # or [redis]; neither for one process
```

```python
# settings.py
INSTALLED_APPS = [..., "django_live_fragments"]
LIVE_FRAGMENTS = {
    "BACKEND": "django_live_fragments.backends.pubsub.PubSubBackend",
    "BACKEND_URL": "valkey://localhost:6379/0",
}

# urls.py
from django.urls import include, path

urlpatterns = [
    ...,
    path("_live/", include("django_live_fragments.urls")),
]
```

**Declare a topic once**, as a function both ends import:

```python
# chat/topics.py
def room_messages(room_id: int) -> str:
    return f"room:{room_id}:messages"
```

**Declare the fragment** in your app's `fragments.py`, which is discovered like `admin.py`:

```python
# chat/fragments.py
from functools import cached_property

from django_live_fragments import LiveFragment

from .selectors import rooms_for
from .topics import room_messages


class RoomMessages(LiveFragment):
    name = "chat.messages"
    template = "chat/_messages.html"
    key_type = int  # the room's pk: a key that isn't one is a 404, never a 500

    def allowed(self) -> bool:  # required; `return True` means public
        return self.room is not None

    def refresh_on(self) -> list[str]:
        return [room_messages(self.room.pk)]

    def context(self) -> dict:
        return {"messages": self.room.messages.order_by("-created_at")[:50]}

    @cached_property
    def room(self):
        # Look the key up inside what this user may already see,
        # so another user's room is simply not found.
        return rooms_for(self.request.user).filter(pk=self.key).first()
```

**Its template** is an ordinary one:

```django
{# chat/templates/chat/_messages.html #}
{% for message in messages %}<p>{{ message.author }}: {{ message.text }}</p>{% endfor %}
```

**Render it**, and load the client once in your base template's `<head>`:

```django
{% load static live_fragments %}
<head>
  <script src="{% static 'htmx.min.js' %}" defer></script>
  {% live_fragments_js %}
</head>

{% for room in rooms %}{% live_fragment "chat.messages" key=room.pk %}{% endfor %}
```

**Refresh it where the data changes:**

```python
# chat/services.py
from django.db import transaction
from django_live_fragments import refresh

from .models import Message
from .topics import room_messages


def post_message(room, author, text):
    with transaction.atomic():
        Message.objects.create(room=room, author=author, text=text)
        refresh(room_messages(room.pk))  # sent after commit; nothing on rollback
```

Every browser showing room 2's messages now updates.

**Run it under an ASGI server.** In development,
`uvicorn mysite.asgi:application --reload --timeout-graceful-shutdown 1` (without the timeout,
a reload waits until every open tab is closed), with static files served through
`staticfiles_urlpatterns()`, since uvicorn serves none; in production, as
[the deployment docs](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/deployment.md)
show. `runserver` is WSGI unless `daphne` is installed and listed first in
`INSTALLED_APPS`, and under WSGI the stream raises `ImproperlyConfigured`.

**Where the timing of a change is itself sensitive**, set a small `STREAM_MAX_AGE` in
`LIVE_FRAGMENTS`. A user whose access you revoke loses the fragment at its next refresh,
but their open stream goes on telling them *when* it changes, never what, until it
rotates: up to 1,090 s at the default
([threat model](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/threat-model.md#a-revoked-user)).

**A refresh replaces everything inside the fragment**, so keep what the user works with next
to it: a form, an open delete confirmation, a menu. The user's own click triggers a refresh
too. Links and buttons inside a fragment need an `id`, or a refresh drops the keyboard focus.
See [forms and in-progress input](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/spec/recipes.md#forms-and-in-progress-input).

**Your own htmx inside a fragment** works as anywhere else, with one difference: nine
attributes, among them `hx-target`, `hx-swap` and `hx-confirm`, are not inherited across a
fragment's edge. A button inside a fragment doesn't pick up `hx-target` from your
`<body>`; set it on the button. Links and forms boosted by `hx-boost` do follow the page's
`hx-target`, `hx-swap` and `hx-select`. See
[htmx inside a fragment](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/spec/recipes.md#htmx-inside-a-fragment).

## How it works

```
page render    {% live_fragment %} → allowed()? → render, wrapped in an element
               that names the fragment and its key

stream         the page opens one server-sent-events stream, naming its fragments;
               the server runs allowed() and refresh_on() for each, and subscribes

write          refresh(topic) → after commit → publish on the bus

fan-out        each stream turns the topic into the fragments it affects
               → the browser re-fetches each one through an ordinary Django view
               → allowed() runs again → htmx swaps the new HTML in
```

The browser names fragments, never topics, so a forged request can only ask for less.
Topics never reach the browser.

## The honest limit

**Nothing is automatic.** A write that doesn't call `refresh()` refreshes nothing, and that
includes `QuerySet.update()`, `bulk_create()` and raw SQL. This is deliberate: a topic is an
explicit contract about what a page depends on, and automatic dependency tracking guesses
wrong exactly where it matters — aggregates, permissions, joins.

## Requirements

- Python 3.12+
- Django 5.2 LTS, 6.0 or 6.1
- htmx 2.0.4 or a later 2.x on the page
- An ASGI server that closes open streams when it stops (uvicorn:
  `--timeout-graceful-shutdown`), with HTTP/2 between the browser and the server or its
  proxy
- Templates rendered with the request (`render(request, …)`)
- For more than one process: Valkey or Redis, one bus per project, with no eviction and
  no cluster mode. `[redis]` needs redis-py 8.1 or later; with an older one, install
  `[valkey]`, which works with a Redis server too

## Documentation

- [Reference](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/reference.md):
  every name, setting, check, URL and event
- [Deployment](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/deployment.md):
  the requirements, and uvicorn, Gunicorn, nginx and Caddy configurations
- [Threat model](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/threat-model.md):
  what an attacker can and can't do
- [Alternatives](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/alternatives.md):
  how this package differs from the other ways to do live updates in Django
- [Specification](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/spec/index.md):
  what the package does, precisely
- [Decisions](https://github.com/Schulzjo/django-htmx-live-fragments/tree/main/docs/decisions):
  why it is this way, and what was rejected

## How it was built

This package was written by an AI coding agent (Claude, in Claude Code), not by hand. Its
specification was derived from an earlier prototype. The maintainer set the goals, approved
the specification and the plan of each piece of work, and decided the design questions the
agent raised. Each pull request's commit names the model that wrote it.

The work was held to a process instead:

- **Specification first.** The
  [specification](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/spec/index.md)
  was reviewed in rounds until it could be built as written. Design choices and the
  alternatives rejected are in the
  [decisions](https://github.com/Schulzjo/django-htmx-live-fragments/tree/main/docs/decisions).
- **Tests first, tied to the spec.** Each test names the spec section it proves, and CI
  fails while a section that promises behaviour has no test. The tests run in three
  browser engines, against a real Redis or Valkey bus, and behind nginx and Caddy.
- **Review before merge.** A separate reviewer agent checked each pull request for wrong
  behaviour and for tests that would pass on broken code. Some pull requests were merged by
  the agent itself, once CI and that review passed.
- **Open rules.** The rules the agent works under are in
  [AGENTS.md](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/AGENTS.md)
  and [`.claude/`](https://github.com/Schulzjo/django-htmx-live-fragments/tree/main/.claude).

No independent human has reviewed the code or the
[threat model](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/docs/threat-model.md)
yet.

## License

BSD-3-Clause. See
[LICENSE](https://github.com/Schulzjo/django-htmx-live-fragments/blob/main/LICENSE).
