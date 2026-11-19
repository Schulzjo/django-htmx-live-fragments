# A fragment declares its wrapper's tag, and the default is a `<div>`

Status: accepted · Supersedes: — · Superseded by: — · Revisit: —

## Context

Every fragment is rendered inside a wrapper element that carries its `hx-*` and
`data-lf-*` attributes. HTML restricts what some elements may contain: a `<table>`,
`<tbody>` or `<tr>` accepts no `<div>`, and a `<ul>` accepts only `<li>`. The browser's
parser doesn't reject a `<div>` wrapper in a table, it moves it out, in front of the
table, with no error anywhere: the page renders with its rows in the wrong place, and
every response is a 200. Live rows in a table and live items in a list are among the first
things an htmx user builds, and the live-list recipe's container of items is exactly that
shape.

## Decision

- `LiveFragment.tag` is the wrapper's element name, `"div"` by default.
- It is set on the class, not passed to the template tag: the refresh view builds a
  fragment from its name and key alone, and must emit the wrapper the page rendered.
- It must match `[a-z][a-z0-9-]*`, which admits every HTML element name and custom
  elements; otherwise defining the class raises `ImproperlyConfigured`.
- The fragment's template holds the wrapper's children: for `tag = "tr"`, the `<td>`s.
- The client finds fragments by `data-lf-fragment`, never by element name.

## Alternatives

- **State the limit.** A live table is then one fragment, and live rows need a layout
  built from `<div>`s. No new name, but the failure it leaves is the silent one above,
  and it rules out the container-of-items pattern for tables and lists.
- **No wrapper: put the attributes on the template's root element.** Any element could
  then be a fragment, but the template author would have to emit them on every render,
  and a template that forgets them works once and then is deaf, which the one render
  path exists to prevent.
- **A `tag=` argument on `{% live_fragment %}`.** The refresh view never sees the tag's
  arguments, so the first refresh would swap a `<div>` in.
- **An allowlist of tags.** It would catch `tag = "tabel"`, but it would also refuse
  custom elements, and a typo already shows at first paint.
- **`display: contents` on a `<div>` wrapper.** A styling fix; the parser has moved the
  `<div>` out of the table before any style applies.

## Consequences

- One concept, rarely touched: `tag`.
- The package checks the name's format, not whether the element suits its parent or can
  hold content. `html`, `head`, `body` and `title` can't be a fragment: htmx parses a
  response that starts with `html` or `body` as a document, strips a `head` element
  before parsing, and turns a `title` at the root into the page's title.
- Verify mode parses the response it fetches inside a `<template>`, as htmx does: parsed
  inside a `<div>`, a `<tr>` is dropped.

## Evidence

- The HTML parser's "foster parenting" moves any element a table doesn't allow to just
  before the `<table>`, and reports nothing.
- htmx 2.0.7's `makeFragment` wraps a response that doesn't start with `<html>` or
  `<body>` in a `<template>` before parsing it, and a template's content accepts a `<tr>`
  or an `<li>` at its root. The `outerHTML` swap of a `<tr>` wrapper is on the list of
  facts verified in a browser.
