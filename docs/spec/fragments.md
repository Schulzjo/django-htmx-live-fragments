# Fragments, rendering and the refresh view

## `LiveFragment`

- `__init__(self, request, key=None)` stores `self.request` and `self.key` (a `str` or
  `None`) and does nothing else.
- A subclass that sets `name` in its own class body is **registered when the class is
  defined** (`__init_subclass__`). One that doesn't, even if it inherits a `name` from a
  registered class, is an abstract base and isn't registered.
- `name` must match the name format ([wire-format.md](wire-format.md#refs-and-keys));
  otherwise defining the class raises `ImproperlyConfigured`.
- A registered subclass must override `allowed()`, or registering it raises
  `ImproperlyConfigured`. An override anywhere in the MRO counts, so a project-wide base
  such as `MembersOnly(LiveFragment)` can supply it.
- **`allowed()` returns `True` or `False`.** Anything else raises `ImproperlyConfigured`,
  naming the fragment and the type returned, wherever it is called: a coroutine, a generator,
  a method that wasn't called and a tuple are all truthy, and would let everyone in. So a
  fragment that loads an object writes `return self.room is not None`.
- `allowed()`, `refresh_on()`, `context()`, `version()` and `key_type` are synchronous.
  Defining a registered fragment with an `async def` for one of them raises
  `ImproperlyConfigured`, naming it, and so does a `key_type` that isn't callable. A
  `version()` that returns an awaitable raises it at render.
- Two *different* classes under one name raise `ImproperlyConfigured`, naming both
  modules. The same class again (same `__module__` and `__qualname__`, as on a module
  reload) replaces the entry. A module imported under two paths (`chat.fragments` and
  `myproject.chat.fragments`) yields two different classes and raises: a `sys.path`
  mistake, which the message shows.
- `refresh_on()` defaults to `[]`, `context()` to `{}`. The package calls `refresh_on()`,
  `context()` and `version()` only on an instance whose `allowed()` returned true, so
  they may rely on what `allowed()` loaded. A stream connect calls `allowed()` for every
  fragment on the page, none of them seeded, so in a list keep it to a light check
  ([recipes.md](recipes.md#pattern-b-a-live-container-with-live-items), "what a stream
  connect costs").
- `key_type` is a callable, `str` by default; a fragment keyed by an integer or UUID
  primary key sets `key_type = int` or `uuid.UUID`. A key the fragment can't accept is
  malformed ([wire-format.md](wire-format.md#refs-and-keys)), so a forged key of the wrong
  type gets a 404 instead of making the lookup raise. `self.key` stays a `str`.
  Any callable that takes the key works: a type, a function, or a classmethod for a key made
  of two values, whose `__str__` gives the key back:

  ```python
  @dataclass(frozen=True)
  class PriceKey:
      product_id: int
      currency: str

      @classmethod
      def parse(cls, key: str) -> "PriceKey":
          product_id, currency = key.split("-")  # a ValueError makes the key malformed
          return cls(int(product_id), currency)

      def __str__(self) -> str:
          return f"{self.product_id}-{self.currency}"


  class Price(LiveFragment):
      key_type = PriceKey.parse
      ...
  ```

  Setting `key_type` also makes the key required: a missing one is malformed too, so
  `self.key` is never `None` in such a fragment, and with `key_type = uuid.UUID`,
  `uuid.UUID(self.key)` can't raise. A fragment keyed by text sets `key_type = str`. One class can't serve both `x`
  and `x:7` while it sets `key_type`: write two, or leave `key_type` out and check
  `self.key` in `allowed()`.
- `tag` is the wrapper's element name, `"div"` by default. A fragment that is a table row
  or a list item sets `tag = "tr"` or `"li"`, and its template holds the wrapper's
  children (the `<td>`s). It must match `[a-z][a-z0-9-]*`; otherwise defining the class
  raises `ImproperlyConfigured`. A `<div>` inside a `<table>` or a `<ul>` is not an
  error to the browser: it moves the `<div>` out, silently.
- `version()` defaults to `None`. A fragment that defines it returns a string that changes
  whenever something it shows changes (`f"{last_updated}:{count}"`), the set and order of the
  fragments nested in it included. The client keeps a fragment whose version a refresh didn't
  change ([client.md](client.md#results)), and verify mode compares it
  ([client.md](client.md#verify-mode)). **So a version that leaves something out leaves the page
  stale, and verify mode can't see it.** Build it from a query with a total order
  (`order_by("position", "pk")`): without one, PostgreSQL may return the same rows in another
  order, and the version changes by itself.
- `template` is a template name or, on Django 6.0 and later, a template partial
  (`"chat/room.html#messages"`). A registered fragment must set one that loads; the
  system check `django_live_fragments.E001` reports one that doesn't
  ([settings.md](settings.md#system-checks)).

**Why:** [`allowed()` is required](../decisions/2026-11-07-allowed-is-required.md), [register by subclassing](../decisions/2026-11-07-register-by-subclassing.md), [verify mode](../decisions/2026-11-07-verify-mode.md), [an unchanged version is not swapped](../decisions/2026-12-24-an-unchanged-version-is-not-swapped.md), [a keyed fragment declares its key type](../decisions/2026-11-07-a-keyed-fragment-declares-its-key-type.md), [a fragment declares its wrapper's tag](../decisions/2026-11-07-a-fragment-declares-its-wrapper-tag.md)

### Seeding

Tag arguments other than `key` are set on the instance before `allowed()` runs:
`{% live_fragment "board.card" key=card.pk card=card %}` sets `self.card`.

- Only names declared as a `cached_property` on the class or a base are accepted,
  `functools.cached_property` or Django's `django.utils.functional.cached_property`
  (neither subclasses the other); anything else, such as a typo, raises
  `TemplateSyntaxError`.
- The set value shadows the `cached_property` (both are non-data descriptors), so at first paint
  `self.card` comes from the view's batch query, and on a refresh the property runs its
  own scoped lookup.
- Only the tag seeds. The refresh view and the stream build instances from `request` and
  `key` alone, so a page whose fragments are all seeded still runs their lookups at every
  stream connect. In a test of a list's query count, count the connect as well as the page.
- **The seeded object must come from a query already scoped to the user.** The tag can't
  check this; it is [rule 1](index.md#rules-the-package-cannot-check) in another form.

## Registry and discovery

- `apps.ready()` runs `autodiscover_modules("fragments")`. It isn't configurable.
- A fragment registers when its class is defined, so it can live in any module
  `fragments.py` imports; to keep fragments beside their views, `fragments.py` can be a
  single `from . import views`.
- Only the web process needs the registry. Publishing never consults it.
- **Test helper:** `django_live_fragments.testing.isolated_registry()` is a context manager
  that gives a test its own empty registry and restores the global one afterwards.
  Without it, a fragment class defined in a test leaks into every later test. The package
  doesn't import pytest; a project that wants a fixture writes it:

  ```python
  @pytest.fixture
  def registry():
      with isolated_registry():
          yield
  ```

**Why:** [register by subclassing](../decisions/2026-11-07-register-by-subclassing.md)

## The template tags

`{% load live_fragments %}` provides two tags.

**`{% live_fragment "<name>" [key=…] [seed=…]… %}`** builds the instance from
`context.request`, which Django sets whenever a template is rendered with a request, and
`key`; it needs no context processor. Every argument, the name included, is any template
expression (`{% live_fragment fragment_name key=obj.pk %}` in a generic include), resolved
when the tag renders. It applies seeding and calls `allowed()`. If that is false it
renders nothing, not even the wrapper; otherwise it renders through
[the one render path](#one-render-path). It raises `TemplateSyntaxError` when it renders,
never when the template is loaded, for:

- a template rendered without a request, with a message naming the fix (render it with
  the request: `render(request, …)`);
- an unknown name;
- a malformed key ([wire-format.md](wire-format.md#refs-and-keys)), so no key that can't
  survive a URL path segment or the ref separator, or that the fragment couldn't accept
  back, reaches the page;
- no `key` for a fragment that sets `key_type`, with a message naming the fragment.

**`{% live_fragments_js %}`** renders the client's `defer` script tag,
`live_fragments/client.js` through `{% static %}`, once, in the base template's `<head>`.
The script starts on `DOMContentLoaded`, so it runs after htmx whatever the tag order. The
tag is the script's whole configuration, in three attributes internal to the package:
`data-lf-stream-url`, reversed from wherever `django_live_fragments.urls` is included, so
the client never assumes `/_live/`; `data-lf-heartbeat`, `HEARTBEAT_SECONDS`, so the
client can tell a silent stream ([client.md](client.md#reconnecting)); and
`data-lf-verify`, present when verify mode is on. It belongs in `<head>`: with `hx-boost`, htmx swaps `<body>` and re-runs its
scripts, and a second run of this one only logs an error ([client.md](client.md#subscribing), "start-up"). A boosted navigation is just a
change of the fragment set ([stream.md](stream.md#stream-lifecycle)).

Its one argument, `verify`, defaults to `False`. `{% live_fragments_js verify=True %}`
switches on verify mode ([client.md](client.md#verify-mode)); the value is any template
expression, so it can be per user: `verify=request.user.is_staff` reads the template
variable `request`, which needs the `request` context processor (`startproject`
configures it); without it the expression is `''`, with no error, and verify mode stays
off.

**Why:** [the "refresh" vocabulary](../decisions/2026-11-07-refresh-vocabulary.md), [verify mode](../decisions/2026-11-07-verify-mode.md)

## One render path

`render_fragment(fragment)` is the only function that renders a fragment. The template tag
and the refresh view both call it, and both emit the wrapper:

```html
<div data-lf-fragment="chat.messages" data-lf-key="2" data-lf-at="1761400000123"
     hx-get="/_live/f/chat.messages/2/" hx-trigger="lf:refresh consume"
     hx-target="this" hx-swap="outerHTML transition:false swap:0s" hx-sync="this:replace"
     hx-select="unset" hx-select-oob="unset" hx-confirm="unset" hx-prompt="unset"
     hx-push-url="false" hx-replace-url="false"
     hx-disinherit="hx-target hx-swap hx-sync hx-select hx-select-oob hx-confirm hx-prompt hx-push-url hx-replace-url">…</div>
```

- **The wrapper is closed to htmx inheritance, both ways.** htmx reads the attributes
  listed in [recipes.md](recipes.md#htmx-inside-a-fragment) from the nearest ancestor that
  sets them. The wrapper sets each one itself,
  so a page-level `hx-target`, `hx-select`, `hx-confirm` or `hx-push-url` can't send a
  refresh to another element, empty it, ask the user to confirm it, or put its URL in the
  address bar. `hx-disinherit` names the same ones, so an `hx-post` button inside the
  fragment doesn't inherit the wrapper's target, swap or sync. Every other attribute is
  inherited through the wrapper as usual. A boosted link or form inside the fragment gets
  the page's target, swap and select back from the client
  ([client.md](client.md#boosted-links-and-forms)). What this means for markup inside a fragment
  is in [recipes.md](recipes.md#htmx-inside-a-fragment).

- **A refresh stays at its wrapper and swaps at once.** `consume` stops `lf:refresh` at the
  first wrapper it reaches, so refreshing a nested fragment doesn't also refresh every
  fragment around it. `transition:false swap:0s` override an app's
  `htmx.config.globalViewTransitions` and `htmx.config.defaultSwapDelay`, so the new
  wrapper is in place before `htmx:afterRequest` and a pending refresh finds it, and
  initialises it before triggering it ([client.md](client.md#refreshing)). A refresh is never animated by a view transition.
- The wrapper's element is the fragment's `tag`, a `<div>` unless the class sets another
  ([`LiveFragment`](#livefragment)); its attributes are the same for every tag.
- The template is rendered with the request, so context processors run (`csrf_token`,
  `user`). Its context is `context()` plus `fragment` (the instance) and `key`; on a clash,
  `context()` wins.
- **Context processors run once per fragment**, and once for the page itself: 51 times on
  the first paint of a page with 50 fragments. Seeding doesn't change that. One that
  queries the database should return a lazy value (`SimpleLazyObject`, or a function the
  template calls), so that only a template that uses it pays.
- An unkeyed fragment has no `data-lf-key`, and its `hx-get` is `/_live/f/<name>/`.
- `data-lf-version` carries `version()`, and is omitted when it is `None`. `version()` is
  called before the template renders: a write between the two leaves the version older
  than the content, so [verify mode](client.md#verify-mode) checks the fragment again
  rather than taking a stale one for fresh.
- `data-lf-at` is the server time, in milliseconds, at which the **request started**,
  recorded before the view runs; the client derives `since` from it
  ([stream.md](stream.md#stream-lifecycle)). Every read the page makes comes later, so no
  publish that changed it is older than `since`. The time of the render would come after
  the view's queries (and after the transaction's snapshot under `ATOMIC_REQUESTS`), and a
  slow page could open a gap wider than `CATCH_UP_MARGIN`.
- The package records that time without a middleware: a receiver of Django's
  `request_started` signal, connected in `apps.ready()`, stamps it on the ASGI scope (the
  WSGI environ under Django's test client), which the request object shares. A request
  that never sent the signal, such as one built by `RequestFactory`, is stamped at its
  first fragment render instead, and every fragment it renders shares that time. That is
  later than the request's reads, so it is for tests only.
- `data-lf-*` is the package's only attribute prefix.

A response without the wrapper works once, and then the fragment is deaf: its `hx-*` and
`data-lf-*` attributes left with the old element. So no caller of `render_fragment` skips
the wrapper.

**Why:** [no push mode](../decisions/2026-11-07-no-push-mode.md), [the wrapper is closed to htmx inheritance](../decisions/2026-11-07-the-wrapper-is-closed-to-htmx-inheritance.md), [a fragment declares its wrapper's tag](../decisions/2026-11-07-a-fragment-declares-its-wrapper-tag.md), [client-side coalescing](../decisions/2026-11-07-client-side-coalescing.md)

## The refresh view

`GET /_live/f/<name>/` and `GET /_live/f/<name>/<key>/`. Every response the view sends
itself (200, 403 and 404) carries the header **`LF-Response: 1`**, and the client acts on
a status only when it is there:

| Response | When |
|---|---|
| 200 + wrapper, marked | `allowed()` is true |
| 403, marked | `allowed()` is false: no permission, or the keyed object is gone from the user's scope |
| 404, marked | unknown name, or a malformed or missing key ([wire-format.md](wire-format.md#refs-and-keys)) |
| anything else, marked or not | the view failed, or something between the browser and the view answered |

The client's side of each row is in [client.md](client.md#results). The header tells the
view's own answers from a proxy's 403 or 404 and from a login page reached through a
redirect, so neither removes live content nor is swapped into the fragment.

**Why:** [a response counts only from the refresh view](../decisions/2026-11-07-a-response-counts-only-from-the-refresh-view.md)

A deleted object and a revoked permission look the same: with the recommended lookup
([rule 1](index.md#rules-the-package-cannot-check)), both make `allowed()` false. The
browser learns only that the fragment is gone, never why. An app that wants to say
"deleted" listens for `lf:gone`.

The view never redirects, anonymous users included: htmx would follow a redirect to the
login page and swap it into the fragment. It is marked `login_not_required`, so Django's
`LoginRequiredMiddleware` leaves it alone, and `never_cache`, because its responses are
per-user.
