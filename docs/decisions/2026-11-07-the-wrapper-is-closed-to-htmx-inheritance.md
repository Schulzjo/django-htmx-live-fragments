# The wrapper is closed to htmx inheritance, both ways

Status: accepted · Supersedes: — · Superseded by: — · Revisit: htmx changes which attributes are inherited, or how `hx-disinherit` resolves

## Context

htmx resolves most request attributes by walking up from the element to the nearest
ancestor that sets them. The wrapper sits in pages the package didn't write, and around
content the package didn't write, so inheritance crosses it in both directions:

- **Into the refresh.** A layout with `hx-target="#main"` on `<body>` sends every refresh
  into `#main`. An inherited `hx-select` picks a node the response doesn't have and swaps
  in nothing; `hx-confirm` or `hx-prompt` opens a dialog on every publish; `hx-push-url`
  puts `/_live/f/…` in the address bar.
- **Out of the wrapper.** The wrapper's own `hx-swap="outerHTML"` and
  `hx-sync="this:replace"` reach every `hx-*` element in the fragment's template. A button
  with `hx-post` swaps its own `outerHTML`, and shares the wrapper's sync scope, so an
  arriving refresh aborts the user's request and the user's click aborts the refresh.

Each of these works in the package's own tests, whose pages set no attributes on
ancestors, and fails in an app that does.

## Decision

The wrapper sets every inherited attribute that decides where a refresh goes or whether it
is asked about: `hx-target="this"`, `hx-swap`, `hx-sync`, `hx-select="unset"`,
`hx-select-oob="unset"`, `hx-confirm="unset"`, `hx-prompt="unset"`, `hx-push-url="false"`
and `hx-replace-url="false"`. Its `hx-disinherit` names the same nine, so none of them
reaches the fragment's content.

Attributes that add to a request without redirecting it are left alone: `hx-headers`,
`hx-indicator`, `hx-ext`, `hx-vals`, `hx-include`, `hx-params`, `hx-disabled-elt` and
`hx-boost`. A page-level CSRF header or indicator applying to refreshes is intended, and
the refresh view ignores the query string.

## Alternatives

- **Set only `hx-target="this"`.** Fixes the commonest case, but without `hx-disinherit`
  it makes the leak worse: every untargeted `hx-*` element inside the fragment would then
  swap its response over the whole wrapper.
- **`hx-disinherit="*"`.** One short attribute, but htmx stops the walk at an element that
  disinherits a name, so links inside a fragment would lose a page-level `hx-boost` and
  fall back to full page loads.
- **Make the request with `htmx.ajax()` and no `hx-*` attributes.** The target and swap
  would be fixed in code, but `hx-confirm`, `hx-select` and `hx-push-url` are still read
  from the source element's ancestors, and `lf:refresh` would stop being a trigger an app
  can fire by hand.
- **Document it: "don't set these on an ancestor".** The failure is silent and lands in
  another team's layout file.

## Consequences

- An element inside a fragment doesn't inherit these nine attributes from outside the
  fragment: it takes htmx's defaults unless it, or an element between it and the wrapper,
  sets them. An app that relies on a page-level `hx-target` for buttons inside a fragment
  repeats it there.
- The wrapper's opening tag is long. It is rendered in one place.
- Extensions are not closed. `hx-ext` passes through, so the `response-targets`
  extension's `hx-target-*` on an ancestor redirects a refresh's non-200 response: htmx
  runs an extension after the client's `htmx:beforeSwap` listener, and the extension
  sets `shouldSwap` again. Ignoring the extension on the wrapper would also cut it off
  from the fragment's content, so the limit is stated in the recipe instead.
- The list is tied to htmx 2.x's set of inherited attributes; the browser test that pins
  it runs against the oldest and newest 2.x.

## Evidence

Read in htmx 2.0.7: `getClosestAttributeValue` serves `hx-target`, `hx-swap`, `hx-sync`,
`hx-select`, `hx-select-oob`, `hx-confirm`, `hx-prompt`, `hx-push-url`, `hx-replace-url`,
`hx-params`, `hx-encoding` and `hx-boost`. The walk stops at the first element that sets
the attribute, and a value of `unset` resolves to none. For an ancestor whose
`hx-disinherit` names the attribute it returns `unset` whether or not that ancestor sets
it, which is why `*` cuts `hx-boost` off too. An inherited `hx-target="this"` resolves to
the element that declares it, not the one making the request. Verified in a
browser, against htmx 2.0.4 and 2.0.11 in Chromium, Firefox and WebKit, by
`tests/browser/test_wrapper_inheritance.py`: the required tests "inheritance, page to
wrapper" and "inheritance, wrapper to content", and a boosted link inside a fragment.
