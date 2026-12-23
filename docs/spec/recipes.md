# Recipes

Patterns that need no extra API. They are in the spec because their behaviour is tested
([acceptance.md](acceptance.md#required-tests)).

## Live lists

A fragment can't make *new* things appear: a card another user adds has no element on
anyone's page, so nothing subscribes to it. Additions, removals and re-ordering need the
**list itself** to be live. There are two patterns; start with A.

**Topics for a list.** Two kinds, so each change publishes exactly what it affects:

```python
# board/topics.py
def board_cards(board_id: int) -> str:  # membership: a card added, removed, moved, re-ordered
    return f"board:{board_id}:cards"


def card_content(card_id: int) -> str:  # the content of one card
    return f"card:{card_id}"
```

Each business event publishes from the service that handles it
([publishing.md](publishing.md#publish-where-the-change-happens)):

| Business event (service function) | Publishes |
|---|---|
| `create_card`, `delete_card` | `board_cards(board)` |
| `move_card` to another board | `board_cards(old)` **and** `board_cards(new)` |
| `reorder_cards`, or an edit to a field the list sorts or filters on | `board_cards(board)` |
| `edit_card` (content only) | `card_content(pk)`, plus `board_cards(board)` in pattern A |

**Why:** [topics are plain strings](../decisions/2026-11-07-topics-are-plain-strings.md)

### Pattern A: the list is one fragment

The cards are plain markup inside the list's template.

```python
class BoardCards(LiveFragment):
    name = "board.cards"
    template = "board/_cards.html"
    key_type = int

    def allowed(self):
        return self.board is not None

    def refresh_on(self):
        return [board_cards(self.board.pk)]

    def context(self):
        return {"cards": self.board.cards.order_by("position")}  # one batch query

    @cached_property
    def board(self):
        return boards_for(self.request.user).filter(pk=self.key).first()
```

Every change re-renders the whole list with one batch query: one ref, nothing to get
wrong. It is right while the list is short (up to about 100 items) and edits aren't
continuous.

### Pattern B: a live container with live items

The container refreshes on membership, and each card refreshes on its own content.

```django
{# board/_cards.html — the container's template #}
{% for c in cards %}
  {% live_fragment "board.card" key=c.pk card=c %}   {# seeded from the batch #}
{% endfor %}
```

```python
class BoardCard(LiveFragment):
    name = "board.card"
    template = "board/_card.html"
    key_type = int

    def allowed(self):
        return self.card is not None

    def refresh_on(self):
        return [card_content(self.card.pk)]

    def context(self):
        return {"card": self.card}

    @cached_property
    def card(self):  # used only on a single-card refresh; seeded at first paint
        return Card.objects.filter(board__in=boards_for(self.request.user), pk=self.key).first()
```

- **First paint:** one batch query for the container; each card is seeded from it.
- **Bob edits card 7:** `card_content(7)` is published, and only card 7 re-renders.
- **Bob deletes card 7:** `board_cards` fires, and the container re-renders without it. (A
  refresh of card 7 itself would get a 403 and fire `lf:gone`.) Either way card 7 leaves
  the page, and the fragment-set check drops its ref from the stream.
- **Bob adds card 9:** `board_cards` fires, the container re-renders with card 9, and the
  handover subscribes it ([stream.md](stream.md#stream-lifecycle)).
- **A card refresh in flight when the container swaps** lands in a detached element, and
  the container may have rendered that card before its edit committed. So the client
  refreshes the card once more after the container's swap
  ([client.md](client.md#refreshing), "a swap in flight"); its per-ref state doesn't
  depend on the element.

**When the items are table rows or list items,** the item fragment sets its wrapper's
element, and its template holds only the cells:

```python
class OrderRow(LiveFragment):
    name = "orders.row"
    template = "orders/_row.html"  # the <td>s; the wrapper is the <tr>
    tag = "tr"
    key_type = int
    ...
```

The container's template then loops inside its own `<table><tbody>`. Without `tag`, the
browser moves each `<div>` wrapper out of the table, with no error
([fragments.md](fragments.md#livefragment)).

Use pattern B when item edits are frequent, membership changes rare, and the list well
inside the limits on the connect path ([stream.md](stream.md#limits-on-the-connect-path)):
in practice up to about 100 items with integer keys, 50 with UUIDs. A longer
list needs pattern A or pagination. Membership changes cost
more in B: each changes the fragment set on every viewer's page, and each handover re-runs
`allowed()` and `refresh_on()` for every card. Keep **one level of nesting**, a container
of items; deeper nesting works, but every container refresh re-renders everything inside
it.

### Filtered, sorted and paginated lists

The refresh view receives only the name and the key, never the page's query string, so a
list's state lives in the key (`key="7-open-p2"`, parsed in a `cached_property`) or on the
server (the user's saved filter or search). The key format
([wire-format.md](wire-format.md#refs-and-keys)) covers simple filters, not free text.
Carrying the page's query parameters into the refresh is a possible later extension.

### Append-only feeds

Chat and activity logs are pattern A with a bounded query (the last 50 messages).
Appending only the new item is a possible later optimisation.

### The services for a list

```python
# board/services.py
def create_card(board, **fields):
    with transaction.atomic():
        new = board.cards.create(**fields)
        refresh(board_cards(board.pk))
    return new


def edit_card(card, **fields):
    with transaction.atomic():
        for name, value in fields.items():
            setattr(card, name, value)
        card.save(update_fields=list(fields))
        refresh(card_content(card.pk))
        if fields.keys() & {"position", "status"}:  # the fields the list sorts or filters on
            refresh(board_cards(card.board_id))


def delete_card(card):
    board_id = card.board_id
    with transaction.atomic():
        card.delete()
        refresh(board_cards(board_id))
```

`move_card` is in [publishing.md](publishing.md#publish-where-the-change-happens). In
pattern A, `edit_card` always publishes `board_cards` too, because the list renders the
content.

## Client-side widgets

**A refresh replaces everything inside the fragment, including state that exists only in
the browser.** For a chart (echarts, Chart.js), a map or any JavaScript widget, the
`outerHTML` swap throws away the element it drew into, with its zoom, legend selection and
open tooltips, and the undisposed instance leaks memory on every refresh. An inline
`<script>` in the fragment re-runs on every swap and draws a new widget each time.

No special support is needed: the fragment renders **data**, and a little app JavaScript
owns the widget's lifecycle. Everything else works as for any fragment.

**Render the data as JSON** with Django's `json_script` filter, which escapes it safely,
and build the chart's option dict in `context()`:

```python
class SalesChart(LiveFragment):
    name = "dashboard.sales"
    template = "dashboard/_sales.html"

    def allowed(self):
        return self.request.user.has_perm("sales.view_report")

    def refresh_on(self):
        return [sales_totals()]

    def context(self):
        return {"option": {"xAxis": {...}, "series": [{"type": "line", "data": daily_totals()}]}}
```

**Option A: re-initialise on every swap.** Simple; right for small widgets that change
rarely. Zoom and selection are lost on every update.

```django
{# dashboard/_sales.html #}
<div class="chart" data-chart></div>
{{ option|json_script:"sales-option" }}
```

**Option B: keep the widget and swap only its data (recommended).** htmx's `hx-preserve`
keeps an element, matched by its `id`, untouched across a swap, so only the JSON next to
the chart is replaced and the existing instance gets the new data: an animated transition
that keeps zoom, legend and tooltips.

```django
{# dashboard/_sales.html #}
<div id="chart-sales" class="chart" data-chart hx-preserve></div>
{{ option|json_script:"chart-sales-data" }}
```

A preserved element needs an `id` unique on the page; for a keyed fragment, include the
key (`id="chart-sales-{{ key }}"`).

**One lifecycle script serves both options**, once in the app's own JS:

```js
// First paint and every swap: htmx fires htmx:load on all new content.
htmx.onLoad((root) => {
  root.querySelectorAll("[data-chart]").forEach((el) => {
    const data = document.getElementById(el.id + "-data") ?? el.nextElementSibling;
    const option = JSON.parse(data.textContent);
    const chart = echarts.getInstanceByDom(el) ?? echarts.init(el);   // B: the same instance
    chart.setOption(option, { replaceMerge: ["series"] });
  });
});

// Dispose a widget once its element has really left the page. The check is deferred
// because a preserved element is detached during the swap and attached again after it.
document.addEventListener("htmx:beforeCleanupElement", (e) => {
  const el = e.target;
  if (!el.matches?.("[data-chart]")) return;
  setTimeout(() => { if (!el.isConnected) echarts.getInstanceByDom(el)?.dispose(); });
});
```

In option A, `getInstanceByDom` finds nothing on the new element, so a new chart is
created and the cleanup handler disposes the old one. In option B it finds the preserved
instance and updates it. A gone fragment (403 or 404) is removed with a `delete` swap
([client.md](client.md#results)), so cleanup runs and its chart is disposed.

## htmx inside a fragment

A fragment's template can use htmx like any other template: buttons, links and forms with
`hx-get` or `hx-post` work, and keep working after every refresh. One thing differs from
the rest of the page.

**Nine attributes are not inherited across a fragment's edge.** htmx normally lets an
element take these from an enclosing element, up to `<body>`. At a fragment they stop, in
both directions:

| | Attributes |
|---|---|
| Stop at the fragment's edge | `hx-target`, `hx-swap`, `hx-sync`, `hx-select`, `hx-select-oob`, `hx-confirm`, `hx-prompt`, `hx-push-url`, `hx-replace-url` |
| Pass through as usual | everything else that htmx inherits, such as `hx-boost`, `hx-headers`, `hx-indicator`, `hx-ext`, `hx-vals`, `hx-include` |

- **A refresh ignores the page's values.** With `<body hx-target="#main">`, a refresh
  still replaces the fragment in place. A page-level `hx-confirm` asks nothing, and a
  page-level `hx-push-url` leaves the address bar alone. The `response-targets`
  extension is the exception (below).
- **An element inside a fragment doesn't see the page's values either.** It takes htmx's
  defaults (swap its own `innerHTML`, no confirmation, no URL change) unless it sets the
  attribute itself, or an element between it and the fragment's edge does. Boosted links
  and forms are the exception (next).
- **A boosted link or form inside a fragment lands where the page's others do.** It
  navigates the page, so it takes `hx-target`, `hx-swap` and `hx-select` from the page as
  if the fragment's edge weren't there: with `<body hx-boost="true" hx-target="#main">`, a
  plain link swaps `#main`, inside a fragment or not. The client does this
  ([client.md](client.md#boosted-links-and-forms)). The other six still stop at the edge:
  if your layout sets `hx-select-oob` or `hx-push-url` for its links, repeat it on the
  links inside a fragment.

```django
{# board/_card.html, inside a page whose <body> sets hx-target="#main" #}
<button hx-post="{% url 'card-archive' card.pk %}">Archive</button>
{# swaps its own innerHTML, not #main #}

<button hx-post="{% url 'card-archive' card.pk %}" hx-target="#main">Archive</button>
{# swaps #main: the attribute is repeated where it is needed #}

<div hx-target="#main">
  <button hx-post="{% url 'card-archive' card.pk %}">Archive</button>
  <button hx-post="{% url 'card-pin' card.pk %}">Pin</button>
</div>
{# both swap #main: inheritance works as usual inside the fragment #}
```

**A button that changes what the fragment shows usually needs no target at all.** Its view
calls `refresh()`, and the fragment refreshes for everyone, the user who clicked included:

```django
<button hx-post="{% url 'card-archive' card.pk %}" hx-swap="none">Archive</button>
```

A page-level CSRF header (`<body hx-headers='{"X-CSRFToken": "…"}'>`) passes through, so
such a button needs nothing more.

**One limit: htmx's `response-targets` extension.** `hx-ext` passes through, and the
extension's `hx-target-*` attributes (`hx-target-error`, `hx-target-404`, `hx-target-5*`)
are not among the nine. Where the extension is active and such an attribute sits on an
ancestor of a fragment, it also receives the fragment's failed and gone refreshes: the
response replaces the element the attribute names, by the wrapper's `outerHTML` swap, so
an empty 403 removes it. The fragment itself is handled as usual
([client.md](client.md#results)). Set `hx-target-*` on the forms that need it, not on
an element around a fragment.

**Why:** [the wrapper is closed to htmx inheritance](../decisions/2026-11-07-the-wrapper-is-closed-to-htmx-inheritance.md)

## Forms and in-progress input

The same rule, with no data-only fix: a refresh replaces a half-filled form and erases
what the user typed. So:

- don't put a form the user is editing inside a live fragment;
- if a fragment must contain one, mark each input `hx-preserve` (with an `id`) and accept
  that the input then never shows server changes;
- or render the editable part outside the fragment and make only the read-only part live.

A morph swap would keep focus, scroll and input state; it is a possible later extension.
