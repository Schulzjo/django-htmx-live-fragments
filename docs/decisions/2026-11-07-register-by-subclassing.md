# A fragment registers itself by subclassing, and lives in `<app>/fragments.py`

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

The refresh view and the stream look fragments up by name, so every fragment must be
registered before the first request. Registration is a side effect of importing the module
that defines it.

## Decision

`LiveFragment.__init_subclass__` registers every subclass that sets `name` in its own
class body; abstract bases don't set it, and a subclass that only inherits one is abstract
too, so a registered fragment can be subclassed for reuse without registering twice. `apps.ready()` autodiscovers one fixed module name, `fragments`, the way
`admin.py` works. It isn't configurable. Two different classes under one name raise at
import; the same class imported again replaces its entry.

## Alternatives

- **An explicit `@register` decorator.** One more thing to remember, and forgetting it
  means a fragment that renders through the tag but 404s on every refresh.
- **A setting listing the modules to autodiscover**, so fragments could live in `views.py`.
  A setting, and a silent one: `autodiscover_modules` skips a module an app doesn't have,
  so a typo in the list does nothing. It would only be needed if processes other than the
  web server needed the registry, and they don't.
- **Relying on the URLconf to import the fragments.** Works for every request, and fails in
  any process that only calls `django.setup()`, such as a management command or a worker.
  `manage.py check` doesn't catch it, because Django's URL checks import the URLconf
  themselves.

## Consequences

- Tests that define fragment classes need `isolated_registry()`, or the classes leak into
  every later test.
- Fragments are discovered through `<app>/fragments.py`. One that lives next to its view is
  registered by importing that module from `fragments.py`.

## Evidence

Publishing needs only a topic string, so only the web process consults the registry, in the
refresh view and the stream. By then `apps.ready()` has run, and a fixed module name covers
every app with nothing to configure or mistype.
