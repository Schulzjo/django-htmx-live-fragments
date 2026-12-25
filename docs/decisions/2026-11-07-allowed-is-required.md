# `allowed()` is required, and `return True` means public

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

A fragment must say who may see it. If the default is permissive, "I forgot" and "anyone may
see this" are the same declaration.

## Decision

Every registered fragment overrides `allowed()`, checked when the class is defined; an
override anywhere in the MRO counts. Public is `def allowed(self): return True`.

It returns `True` or `False`, and it is called in one place, which raises for anything else.
A value that is merely truthy, such as the coroutine of an `async def`, would otherwise let
everyone in with nothing but a warning.

## Alternatives

- **A `public = True` flag alongside `allowed()`.** Two ways to say one thing, plus a rule
  that exactly one of them is set, which needs its own validation and error.
- **A permissive default.** Makes forgetting indistinguishable from intent.
- **A system check that warns about fragments with no permission check.** A warning that can
  be ignored, for a mistake that can instead be made impossible.

## Consequences

One explicit line for public fragments. A project-wide base class can supply `allowed()`
for its subclasses.

## Evidence

A permissive default makes a forgotten check indistinguishable from a deliberate "public".
A check in `__init_subclass__` turns the omission into an `ImproperlyConfigured` at
import, before any request is served. An abstract method would not: it raises `TypeError`
only when the class is instantiated, which for a fragment is the first request that
renders it.
