# Topics are plain strings, declared by plain functions

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

The publisher and every subscribing fragment must produce the same string, and nothing
connects them: a mistyped topic is a publish that succeeds and updates nothing.

## Decision

`refresh_on()` returns `list[str]` and `refresh()` takes a `str`. The documented way to
declare a topic is one function per topic, imported by both ends:

```python
def room_messages(room_id: int) -> str:
    return f"room:{room_id}:messages"
```

"Topic" is a word in the docs, never a name in the API.

## Alternatives

- **A topic pattern class** (`Topic("room:{room_id}:messages").for_(room_id=…)`). It makes
  the string exist once, but it is a class, a new verb, rules about reserved field names
  and validation of format specs, all to provide what a function already does. Its one
  extra, rejecting a pattern whose fields were never filled in, is a `TypeError` for free
  when the function is called with a missing argument.
- **Inline f-strings at each end.** Nothing connects the two ends: no name to grep for, no
  rename, no type.

## Consequences

Nothing stops a caller from writing an f-string inline; the docs recommend against it.

## Evidence

A function provides every property the contract needs, with no library API: it is written
once and imported by both ends; a misspelled or missing argument is a `TypeError` at the
call site; IDEs rename it and type checkers see it.
