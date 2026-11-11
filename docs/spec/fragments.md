# Fragments, rendering and the refresh view

## `LiveFragment`

- `__init__(self, request, key=None)` stores `self.request` and `self.key` (a `str` or
  `None`) and does nothing else.
- A subclass that sets `name` is **registered when the class is defined**
  (`__init_subclass__`). One without `name` is an abstract base and isn't registered.
- `name` must match the name format ([wire-format.md](wire-format.md#refs-and-keys));
  otherwise defining the class raises `ImproperlyConfigured`.
- A registered subclass must override `allowed()`, or registering it raises
  `ImproperlyConfigured`. An override anywhere in the MRO counts, so a project-wide base
  such as `MembersOnly(LiveFragment)` can supply it.
- Two *different* classes under one name raise `ImproperlyConfigured`, naming both
  modules. The same class again (same `__module__` and `__qualname__`, as on a module
  reload) replaces the entry. A module imported under two paths (`chat.fragments` and
  `myproject.chat.fragments`) yields two different classes and raises: a `sys.path`
  mistake, which the message shows.
- `refresh_on()` defaults to `[]`, `context()` to `{}`.
- `key_type` is a callable, `str` by default; a fragment keyed by an integer or UUID
  primary key sets `key_type = int` or `uuid.UUID`. A key the fragment can't accept is
  malformed ([wire-format.md](wire-format.md#refs-and-keys)), so a forged key of the wrong
  type gets a 404 instead of making the lookup raise. `self.key` stays a `str`.
- `tag` is the wrapper's element name, `"div"` by default. A fragment that is a table row
  or a list item sets `tag = "tr"` or `"li"`, and its template holds the wrapper's
  children (the `<td>`s). It must match `[a-z][a-z0-9-]*`; otherwise defining the class
  raises `ImproperlyConfigured`. A `<div>` inside a `<table>` or a `<ul>` is not an
  error to the browser: it moves the `<div>` out, silently.
- `version()` defaults to `None`. A fragment that defines it returns a string that changes
  whenever the data it shows changes (`f"{last_updated}:{count}"`), for verify mode
  ([client.md](client.md#verify-mode)).
- `template` is a template name or, on Django 6.0 and later, a template partial
  (`"chat/room.html#messages"`).

**Why:** [`allowed()` is required](../decisions/2026-11-07-allowed-is-required.md), [register by subclassing](../decisions/2026-11-07-register-by-subclassing.md), [verify mode](../decisions/2026-11-07-verify-mode.md), [a keyed fragment declares its key type](../decisions/2026-11-07-a-keyed-fragment-declares-its-key-type.md), [a fragment declares its wrapper's tag](../decisions/2026-11-07-a-fragment-declares-its-wrapper-tag.md)

### Seeding

Tag arguments other than `key` are set on the instance before `allowed()` runs:
`{% live_fragment "board.card" key=card.pk card=card %}` sets `self.card`.

- Only names declared as `cached_property` on the class are accepted; anything else, such
  as a typo, raises `TemplateSyntaxError`.
- The set value shadows the `cached_property` (a non-data descriptor), so at first paint
  `self.card` comes from the view's batch query, and on a refresh the property runs its
  own scoped lookup.
- Only the tag seeds. The refresh view and the stream build instances from `request` and
  `key` alone.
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

**`{% live_fragment "<name>" [key=…] [seed=…]… %}`** builds the instance from the
context's `request` and `key`, applies seeding, and calls `allowed()`. If that is false it
renders nothing, not even the wrapper; otherwise it renders through
[the one render path](#one-render-path). It raises `TemplateSyntaxError` for:

- no `request` in the context, with a message naming the fix (the `request` context
  processor, or `render(request, …)`);
- an unknown name;
- a malformed key ([wire-format.md](wire-format.md#refs-and-keys)), so no key that can't
  survive a URL path segment or the ref separator, or that the fragment couldn't accept
  back, reaches the page.

**`{% live_fragments_js %}`** renders the client's `defer` script tag, once, in the base
template's `<head>`. The script starts on `DOMContentLoaded`, so it runs after htmx
whatever the tag order. The tag carries the stream URL in a `data-` attribute, reversed
from wherever `django_live_fragments.urls` is included, so the client never assumes
`/_live/`. It must be in `<head>`: with `hx-boost`, htmx swaps `<body>` and re-runs its
scripts, which would open a second stream on every click. A boosted navigation is just a
change of the fragment set ([stream.md](stream.md#stream-lifecycle)).

Its one argument, `verify`, defaults to `False`. `{% live_fragments_js verify=True %}`
switches on verify mode ([client.md](client.md#verify-mode)); the value is any template
expression, so it can be per user (`verify=request.user.is_staff`).

**Why:** [the "refresh" vocabulary](../decisions/2026-11-07-refresh-vocabulary.md), [verify mode](../decisions/2026-11-07-verify-mode.md)

## One render path

`render_fragment(fragment)` is the only function that renders a fragment. The template tag
and the refresh view both call it, and both emit the wrapper:

```html
<div data-lf-fragment="chat.messages" data-lf-key="2" data-lf-at="1761400000123"
     hx-get="/_live/f/chat.messages/2/" hx-trigger="lf:refresh"
     hx-target="this" hx-swap="outerHTML" hx-sync="this:replace"
     hx-select="unset" hx-select-oob="unset" hx-confirm="unset" hx-prompt="unset"
     hx-push-url="false" hx-replace-url="false"
     hx-disinherit="hx-target hx-swap hx-sync hx-select hx-select-oob hx-confirm hx-prompt hx-push-url hx-replace-url">…</div>
```

- **The wrapper is closed to htmx inheritance, both ways.** htmx reads these nine
  attributes from the nearest ancestor that sets them. The wrapper sets each one itself,
  so a page-level `hx-target`, `hx-select`, `hx-confirm` or `hx-push-url` can't send a
  refresh to another element, empty it, ask the user to confirm it, or put its URL in the
  address bar. `hx-disinherit` names the same nine, so an `hx-post` button inside the
  fragment doesn't inherit the wrapper's target, swap or sync. Every other attribute is
  inherited through the wrapper as usual. What this means for markup inside a fragment
  is in [recipes.md](recipes.md#htmx-inside-a-fragment).

- The wrapper's element is the fragment's `tag`, a `<div>` unless the class sets another
  ([`LiveFragment`](#livefragment)); its attributes are the same for every tag.
- The template is rendered with the request, so context processors run (`csrf_token`,
  `user`). Its context is `context()` plus `fragment` (the instance) and `key`; on a clash,
  `context()` wins.
- An unkeyed fragment has no `data-lf-key`, and its `hx-get` is `/_live/f/<name>/`.
- `data-lf-version` carries `version()`, and is omitted when it is `None`.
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

**Why:** [no push mode](../decisions/2026-11-07-no-push-mode.md), [the wrapper is closed to htmx inheritance](../decisions/2026-11-07-the-wrapper-is-closed-to-htmx-inheritance.md), [a fragment declares its wrapper's tag](../decisions/2026-11-07-a-fragment-declares-its-wrapper-tag.md)

## The refresh view

`GET /_live/f/<name>/` and `GET /_live/f/<name>/<key>/`. Every response the view sends
itself (200, 403 and 404) carries the header **`LF-Response: 1`**, and the client acts on
a status only when it is there:

| Response | When | The client then |
|---|---|---|
| 200 + wrapper, marked | `allowed()` is true | swaps it in |
| 403, marked, **never a redirect** | `allowed()` is false: no permission, or the keyed object is gone from the user's scope | treats the fragment as gone |
| 404, marked | unknown name, or a malformed key ([wire-format.md](wire-format.md#refs-and-keys)) | treats the fragment as gone |
| anything else: 5xx, 401, 429, any other status, or any response without `LF-Response` | the view failed, or something between the browser and the view answered | keeps the content, marks it stale and retries; an unmarked 200 is not swapped |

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
