# Reference

Every name `django-htmx-live-fragments` gives you: the Python API, the template tags, the
settings, the system checks, the URLs, the events on the stream and in the page, the
attributes and headers you can see in the browser, the keys on the bus and the log lines.
Each entry links the [specification](spec/index.md) section that states its behaviour
precisely; this page doesn't add to it. How to deploy is in [deployment.md](deployment.md).

## Python API

```python
from django_live_fragments import LiveFragment, refresh
```

### `LiveFragment`

Subclass it in your app's `fragments.py` (discovered like `admin.py`), or in any module
`fragments.py` imports. A subclass that sets `name` in its own class body is registered
when the class is defined; one that doesn't is an abstract base
([fragments.md](spec/fragments.md#livefragment)).

| Name | Default | What it is |
|---|---|---|
| `name` | none | the fragment's public ID, used in templates, URLs and the stream; matches `[a-z0-9_]+(\.[a-z0-9_]+)*`, checked when the class is defined |
| `template` | none | a template name, or on Django 6.0 and later a partial (`"chat/room.html#messages"`); check `django_live_fragments.E001` reports one that doesn't load |
| `key_type` | `str` | a callable a key must round-trip through (`int`, `uuid.UUID`); a key that doesn't is malformed, a 404, never a 500; setting it, even to `str`, makes a missing key malformed too ([wire-format.md](spec/wire-format.md#refs-and-keys)) |
| `tag` | `"div"` | the wrapper's element: `"tr"` for a table row, `"li"` for a list item |
| `allowed()` | required | whether `self.request` may see this fragment and key. It returns `True` or `False`: anything else raises `ImproperlyConfigured` where it is called. Defining a registered fragment without it raises `ImproperlyConfigured`. Look the key up inside what the user may already see ([rule 1](spec/index.md#rules-the-package-cannot-check)) |
| `refresh_on()` | `[]` | the topics this fragment depends on, a list or tuple of strings; each fragment that lists a topic makes its own request when the topic is published, and once more when a page loads within 5 s of it |
| `context()` | `{}` | the template's context, added to `fragment` (the instance) and `key` |
| `version()` | `None` | a string that changes whenever something the fragment shows changes: a refresh that doesn't change it leaves the fragment alone, and [verify mode](spec/client.md#verify-mode) compares it |
| `self.request` | | the request, on the page render, the refresh and the stream connect alike |
| `self.key` | `None` | the key, always a `str`, or `None` for an unkeyed ref |

`__init__(self, request, key=None)` stores `self.request` and `self.key` and does nothing
else. The package calls `refresh_on()`, `context()` and `version()` only after `allowed()`
returned true. The methods and `key_type` are synchronous: defining a registered fragment
with an `async def` for one of them, or a `key_type` that isn't callable, raises
`ImproperlyConfigured`. Each method reads state only through `self`, sharing lookups with
`cached_property`: each may run in a different request. A `cached_property` can also be
seeded from the template tag ([fragments.md](spec/fragments.md#seeding)).

### `refresh(topic, using=None)`

Publishes `topic`, a string (anything else raises `TypeError` at the call), once the transaction on database `using` (`default` when
`None`) commits; at once when none is open; never on rollback. A failed publish is logged
at `ERROR` and never fails the request. It is the only way to publish: a write that
doesn't call it, including `QuerySet.update()`, `bulk_create()` and raw SQL, refreshes
nothing. From async code: `await sync_to_async(refresh)(topic)`
([publishing.md](spec/publishing.md)).

### Also public

| Name | What it is |
|---|---|
| `django_live_fragments.backends.memory.MemoryBackend` | the default backend: one process only, for development and tests ([backends.md](spec/backends.md#the-two-backends)) |
| `django_live_fragments.backends.pubsub.PubSubBackend` | the backend for more than one process, over Valkey or Redis |
| `PubSubBackend.client_library` | `None` picks `valkey` if installed, else `redis`; a one-line subclass sets `"valkey"` or `"redis"` to force one ([backends.md](spec/backends.md#pubsubbackend-and-its-client-libraries)) |
| `django_live_fragments.testing.isolated_registry()` | a context manager that gives a test its own empty fragment registry, and restores the global one after it ([fragments.md](spec/fragments.md#registry-and-discovery)) |
| `Backend`, `Subscription` | the backend interface, documented in [backends.md](spec/backends.md#interface); a custom backend may break in any 0.x release |

The package has no exceptions of its own: configuration mistakes raise Django's
`ImproperlyConfigured`, template misuse its `TemplateSyntaxError`.

## Template tags

`{% load live_fragments %}` provides two tags. Both read `context.request`, so render
templates with the request (`render(request, …)`) ([fragments.md](spec/fragments.md#the-template-tags)).

| Tag | What it does |
|---|---|
| `{% live_fragment "<name>" [key=…] [seed=…]… %}` | builds the fragment from the request and `key`, sets each other argument on it (only `cached_property` names), and renders it inside its wrapper if `allowed()`, or nothing. Every argument is any template expression. An unknown name, a malformed key or a template without a request raise `TemplateSyntaxError` when it renders |
| `{% live_fragments_js [verify=…] %}` | the client's `defer` script tag, once, in the base template's `<head>`, after or before htmx. `verify=True` (any template expression, such as `request.user.is_staff`) switches on [verify mode](spec/client.md#verify-mode) |

## Settings

One dict, `LIVE_FRAGMENTS`; every key has a default. A value of the wrong type or range
raises `ImproperlyConfigured` naming the key; a key the package doesn't read is warning
`django_live_fragments.W002` ([settings.md](spec/settings.md#settings)).

| Key | Default | What it sets |
|---|---|---|
| `BACKEND` | `"django_live_fragments.backends.memory.MemoryBackend"` | the backend's dotted path |
| `BACKEND_URL` | `"valkey://localhost:6379/0"` | the bus, read by `PubSubBackend` only: `valkey://`, `valkeys://`, `redis://`, `rediss://` or `unix://` |
| `HEARTBEAT_SECONDS` | `25` | seconds between the stream's heartbeats, positive and finite; keep it below every proxy's idle timeout |
| `STREAM_MAX_AGE` | `900` | seconds before a planned rotation, randomised ±20%, more than twice `HEARTBEAT_SECONDS`. A stream's request lasts its connect plus at most [the revocation bound](spec/security.md#trust-model), `STREAM_MAX_AGE` + 20% + 10 s, and must end within your platform's request timeout: on Cloud Run, whose default is 300 s, raise the timeout to 1,100 s or more, or set `STREAM_MAX_AGE` to 230 or less ([deployment.md](deployment.md)) |

## Module constants

Not settings: fixed in the package, listed so their names in the spec and the logs mean
something ([settings.md](spec/settings.md#module-constants)).

| Constant | Value | What it bounds |
|---|---|---|
| `MAX_REFS` | 200 | the refs one stream subscribes |
| `URL_BUDGET` | 6,000 bytes, encoded | the stream URL the client builds |
| `CATCH_UP_MARGIN` | 5 s | how far before `since` catch-up looks |
| `LAST_PUBLISHED_TTL` | 1 h | how long the bus keeps a topic's last-published time and the last gap |
| `PUBLISH_TIMEOUT` | 2 s | a publish, and each step of the listener's connect |
| `CONNECT_TIMEOUT` | 5 s | a stream connect's subscribe and reads, together |
| `QUEUE_SIZE` | 1,000 | the topics a stream's queue holds before it refreshes everything |
| `LIVENESS_INTERVAL` | 10 s | the listener's `PING` interval, and its wait for the reply |
| `RECONNECT_BACKOFF` | 0.5 s, doubling to 5 s | the bound of the listener's random reconnect delay |
| `SUBSCRIBE_BATCH` | 10,000 | the topics in one `SUBSCRIBE` of the listener's connect |

## System checks

List an ID in `SILENCED_SYSTEM_CHECKS` to silence it ([settings.md](spec/settings.md#system-checks)).

| ID | Level | Reports |
|---|---|---|
| `django_live_fragments.E001` | error | a registered fragment whose `template` is missing, not found or doesn't compile |
| `django_live_fragments.E002` | error | a `BACKEND` that can't be built: it doesn't import, isn't a `Backend`, or raises when called, such as `PubSubBackend` without its client library (install the `[valkey]` or `[redis]` extra) or with a `BACKEND_URL` it can't parse; the message never holds the URL |
| `django_live_fragments.W001` | warning | `MemoryBackend` configured; only with `manage.py check --deploy`. Silence it if the site really runs one process |
| `django_live_fragments.W002` | warning | a key in `LIVE_FRAGMENTS` the package doesn't read |

## URLs

Under wherever you include `django_live_fragments.urls`; the paths below assume
`path("_live/", include("django_live_fragments.urls"))`. The client finds the stream from
the script tag, so any prefix works ([wire-format.md](spec/wire-format.md#frames)).

| Path | What it serves |
|---|---|
| `/_live/f/<name>/` | the refresh view for an unkeyed fragment: `GET` answers 200 with the wrapper if `allowed()`, an empty 403 if not, an empty 404 for an unknown name or a malformed key, each with the header `LF-Response: 1`. Never redirects, not even an anonymous user; `login_not_required` and `never_cache` ([fragments.md](spec/fragments.md#the-refresh-view)) |
| `/_live/f/<name>/<key>/` | the same, for a keyed fragment |
| `/_live/stream/` | the stream, `text/event-stream`, one per page: `GET` with `f` (a ref, `name` or `name:key`, once per fragment), `since` (the server time in ms to catch up from), `dropped` (how many refs the client left out to keep the URL within `URL_BUDGET`), and on EventSource's own retries the `Last-Event-ID` header, which wins over `since`. 400 without `f`; 503 when the bus doesn't answer within `CONNECT_TIMEOUT`; raises `ImproperlyConfigured` under WSGI ([stream.md](spec/stream.md#the-stream-view)) |

## Stream events

The frames of `/_live/stream/`, each with a `data:` line, empty when there is nothing to
say. Every one but `warning` has an `id`, the server time in ms the stream vouches for
([wire-format.md](spec/wire-format.md#frames)).

| Event | `data` | When |
|---|---|---|
| `heartbeat` | empty | first, with `retry:` (a random 1,000–10,000 ms) and the connect's `since` as its id; then every `HEARTBEAT_SECONDS` |
| `warning` | a JSON object with `dropped_refs` (a count), `failed_refs` and `skipped_refs` (lists of refs), each only when it has a value | at most once per stream, before catch-up, when refs were over `MAX_REFS`, raised or were skipped; refs the client left out (`dropped`) are only logged |
| `refresh` | a JSON list of refs | the refs to re-fetch; a connect's first one is its catch-up |
| `refresh-all` | empty | catch-up is impossible: the listener reconnected to the bus; `since` is missing or malformed, or, less `CATCH_UP_MARGIN`, older than `LAST_PUBLISHED_TTL` or earlier than the last bus gap; or the stream's queue overflowed. Re-fetch every fragment on the page |
| `rotate` | empty | a planned rotation after `STREAM_MAX_AGE`: the client opens a new stream and closes this one, or the server closes it 10 s later ([stream.md](spec/stream.md#stream-lifecycle)) |

## DOM events

The client's events in the page ([client.md](spec/client.md)).

| Event | What it does |
|---|---|
| `lf:refresh` | refreshes a fragment: trigger it on the wrapper or inside it, `htmx.trigger(el, "lf:refresh")` or an `HX-Trigger: lf:refresh` response header. The nearest wrapper at or above the target is refreshed, at most one request in flight and one pending ([client.md](spec/client.md#refreshing)). It swaps also when `version()` is unchanged |
| `lf:gone` | dispatched on a wrapper whose refresh answered a marked 403 or 404, before the client removes it. It bubbles and is cancellable, and `detail` is `{ref, status}`; `preventDefault()` keeps the element, marked `data-lf-gone`, and nothing refreshes it again. Not dispatched again for a mark restored by Back ([client.md](spec/client.md#results)) |

## Attributes and headers

| Name | Where | What it says |
|---|---|---|
| `data-lf-fragment` | the wrapper | the fragment's name |
| `data-lf-key` | the wrapper | its key; absent on an unkeyed fragment |
| `data-lf-at` | the wrapper | the server time in ms when the request that rendered it started |
| `data-lf-version` | the wrapper | `version()`, when it isn't `None` |
| `data-lf-stale` | the wrapper | its last refresh failed: the content is kept and retried until a refresh succeeds. Style it with CSS |
| `data-lf-gone` | the wrapper | an `lf:gone` listener kept it: nothing refreshes it again |
| `data-lf-stream-url`, `data-lf-heartbeat`, `data-lf-verify` | the script tag | the client's configuration, internal to the package |
| `LF-Response` | a refresh view response | `1` on every answer of the refresh view; a status without it is a failure, never "gone", so a proxy's 403 doesn't remove a fragment ([fragments.md](spec/fragments.md#the-refresh-view)) |

The wrapper also sets its own `hx-*` attributes and keeps nine of them from its content;
see [htmx inside a fragment](spec/recipes.md#htmx-inside-a-fragment).

## Bus keys

What `PubSubBackend` writes on Valkey or Redis. `<h>` is the first 32 hex digits of the
topic's SHA-256: topics never appear on the bus in clear
([wire-format.md](spec/wire-format.md#frames)).

| Key | What it is |
|---|---|
| `lf:<h>` | the channel a topic is published on; the payload is the publish time in ms |
| `lf:last:<h>` | a topic's last-published time in ms, kept for `LAST_PUBLISHED_TTL`; catch-up reads it |
| `lf:alive` | set with no expiry: its absence tells a listener the bus lost its data, which makes catch-up impossible |
| `lf:gap` | the time in ms of the last bus gap, kept for `LAST_PUBLISHED_TTL` |

A value in `lf:last:<h>` or `lf:gap` that isn't a time is read as the time of the read, with
a `WARNING` naming the key: delete the key ([wire-format.md](spec/wire-format.md#frames)).

Keep the bus to one project, with no eviction of these keys and no cluster mode
([deployment.md](deployment.md)).

## Logging

One logger, `django_live_fragments` ([settings.md](spec/settings.md#logging)). Which lines need
someone, and what to do: [deployment.md](deployment.md#log-lines-to-act-on).

| Level | Line |
|---|---|
| `ERROR` | a publish failed, naming the topic |
| `ERROR` | a ref's `allowed()`, `refresh_on()` or `key_type` raised at a stream connect, with the traceback, or its `refresh_on()` returned something other than a list or tuple of strings |
| `WARNING` | a stream had more refs than it could subscribe: over `MAX_REFS`, or left out by the client (`dropped`) |
| `WARNING` | the listener lost its bus connection, once per outage |
| `INFO` | the listener reconnected, naming how long it was down, and sent `refresh-all` |
| `WARNING` | in `DEBUG`, with `MemoryBackend`, a publish that reached no subscriber |
| `WARNING` | a time the package keeps on the bus (`lf:last:<h>`, `lf:gap`) isn't one, naming the key |
| `WARNING` | a stream connect was answered 503, with the exception; at most once per `LIVENESS_INTERVAL` per process |
