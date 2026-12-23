# A keyed fragment declares its key's type, and a missing key or one that doesn't parse is malformed

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

The key format, `[A-Za-z0-9_-]{1,64}`, admits every integer, UUID and slug key, so it also
admits `abc` where the fragment expects an integer. The recommended lookup,
`rooms_for(user).filter(pk=self.key)`, raises on such a key: `ValueError` for an integer
primary key, `ValidationError` for a UUID. A key that reaches the lookup unchecked makes
the refresh view answer 500, and makes the stream treat the ref as raising: an `ERROR` line
with a traceback, and retries. The browser only sends keys the tag rendered, so every such
key is forged, and anyone could produce `ERROR` lines and failed renders at will by sending
them.

Leaving the key out does the same. `/_live/f/<name>/` is a URL of every fragment, and code
that parses the key itself, `uuid.UUID(self.key)`, raises when `self.key` is `None`. The
first app built on a release candidate read `key_type` as covering that, and got the 500.

## Decision

- `LiveFragment.key_type` is a callable, `str` by default; `int` and `uuid.UUID` are the
  usual others.
- A key is accepted only if it matches the format, `key_type(key)` succeeds, and
  `str(key_type(key)) == key`. The round trip keeps keys unnormalised: `007`, `1_000` and
  an upper-case UUID are rejected, so the browser still sends back exactly the string the
  tag rendered.
- A key that fails is **malformed**, wherever it is checked: the tag raises
  `TemplateSyntaxError`, the refresh view answers 404, and the stream skips the ref.
- A fragment that **sets** `key_type`, in its class or in a base below `LiveFragment`, is
  keyed, and a missing key is malformed for it. Setting it to `str` counts: it says "keyed
  by text". A fragment that sets none is served with or without a key, as `allowed()`
  decides.
- `self.key` stays a `str`.

## Alternatives

- **Parse the key in every fragment's lookup.** Correct, and needs no API, but every keyed
  fragment repeats a `try`/`except`, and forgetting it produces no error until someone
  forges a key.
- **Treat `ValueError` and `ValidationError` from `allowed()` as "not allowed".** No new
  name, but a genuine bug that raises either becomes a 403, which removes the fragment
  from every page that shows it, and logs nothing.
- **A per-fragment key regex.** As precise, but a UUID pattern is a line of noise, and a
  regex can't express "fits a 64-bit integer".
- **Convert the key, so `self.key` is an `int` or a `UUID`.** Nicer in the lookup, but it
  changes the type of an attribute every keyed fragment reads. Possible later, since
  `key_type` already names the conversion.
- **`int` as the default.** Fits Django's default primary key, but a slug-keyed fragment
  would then fail every key until it declared `str`.
- **A separate `key_required`.** One more name for what `key_type` already says, and
  forgetting it shows nothing until someone types the URL.
- **Require the key only when `key_type` isn't `str`.** A fragment keyed by a slug could then
  not ask for the check, and `key_type = str` would silently mean nothing.

## Consequences

- One concept on the everyday path, `key_type`.
- One class can't serve both `x` and `x:7` while it sets `key_type`: it becomes two, or
  leaves `key_type` out.
- A tag that forgets `key=` raises instead of rendering nothing.
- A fragment keyed by a non-`str` primary key that doesn't declare `key_type` keeps the
  500 on a forged key. The docs' examples declare it, and the docs say so.
- A forged key of the wrong type costs the server a regex match and one call, and answers
  as any malformed key does.

## Evidence

Django raises while building the lookup: `filter(pk="abc")` on an integer primary key
raises `ValueError` ("Field 'id' expected a number"), and a UUID field raises
`ValidationError` for a string that isn't one. `int("1_000")` is 1000 and
`str(uuid.UUID("3F2B…"))` is lower case, which is why acceptance needs the round trip, not
just the parse.
