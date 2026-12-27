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

**When the items have buttons, or CSS that expects them side by side,** put the fragment
inside the item's element, and the buttons next to it:

```django
{# board/_cards.html — the container's template #}
<div class="list-group">
  {% for c in cards %}
    <div class="list-group-item">
      {% live_fragment "board.card" key=c.pk card=c %}   {# only what changes #}
      <button id="card-delete-{{ c.pk }}" hx-get="{% url 'card-delete' c.pk %}"
              hx-target="#card-dialog">Delete</button>
    </div>
  {% endfor %}
</div>
```

A refresh of the card then leaves its buttons alone
([forms and in-progress input](#forms-and-in-progress-input)). The wrapper has no class of
its own, and here it needs none: CSS such as Bootstrap's list group, which styles the first
and last child, sees the items and not the wrappers. Only the container re-renders the
buttons, so a change they show, such as "Pause" turning into "Resume", publishes
`board_cards`.

**What a stream connect costs.** Each connect builds every card again and runs its
`allowed()`, and only the template tag seeds, so the `BoardCard` above costs one query per
card: on every page load, at every rotation and at every membership change. The page's own
query count doesn't show it, because the stream is a request of its own. For a short list
that is fine. For a longer one, read what the user may see once per request, and load the
card only to render it:

```python
def visible_card_ids(request):
    if not hasattr(request, "_visible_card_ids"):
        cards = Card.objects.filter(board__in=boards_for(request.user))
        request._visible_card_ids = set(cards.values_list("pk", flat=True))
    return request._visible_card_ids


class BoardCard(LiveFragment):
    ...

    def allowed(self):
        return int(self.key) in visible_card_ids(self.request)

    def refresh_on(self):
        return [card_content(int(self.key))]
```

A connect then costs the same few queries for any number of cards, because its fragments
share one request ([stream.md](stream.md#the-stream-view)). It suits users who may see
hundreds of cards, not hundreds of thousands: a single card's refresh reads the ids too.

**Let the refresh update the list, not the answer to the action.** A view that deletes a
card and calls `refresh(board_cards(…))` can answer with an empty body. The tab that asked
fetches the list twice: once for the publish, and once for the catch-up of the handover that
follows, since the fragment set changed. That is an extra refresh, never a missed one
([stream.md](stream.md#stream-lifecycle)). Sending the re-rendered list in the answer saves
neither, and is worth it only where the list must also update while the stream is down.

Use pattern B when item edits are frequent, membership changes rare, and the list well
inside the limits on the connect path ([stream.md](stream.md#limits-on-the-connect-path)):
in practice up to about 100 items with integer keys, 50 with UUIDs.
The URL budget is the hard limit, and the fragment's *name* counts for every item: with UUID keys,
112 items fit under an 11-character name and 90 under a 24-character one. A longer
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

### Offering newer data

In a list the user works in, rows must not move by themselves. Leave the list out of any
fragment, and let an empty one say that something changed:

```python
class OrdersChanged(LiveFragment):
    name = "orders.changed"
    template = "orders/_changed.html"  # an empty file

    def allowed(self):
        return self.request.user.is_authenticated

    def refresh_on(self):
        return [orders_of(self.request.user.pk)]

    def version(self):
        seen = orders_for(self.request.user).aggregate(count=Count("pk"), last=Max("updated_at"))
        return f"{seen['count']}:{seen['last']}"
```

```django
<div id="orders">
  <div hidden>{% live_fragment "orders.changed" %}</div>
  <p id="orders-newer" hidden>
    There is newer data. <a href="{{ request.get_full_path }}">Show it</a>
  </p>
  <table>…</table>
</div>
```

```js
// A refresh hands over the wrapper itself; a page or a region that contains it, something larger.
htmx.onLoad((root) => {
  if (root.matches('[data-lf-fragment="orders.changed"]')) {
    document.getElementById("orders-newer").hidden = false;
  }
});
```

- **`version()` keeps the notice honest.** A refresh with nothing new isn't swapped, so the
  catch-up after a page load shows no notice.
- **Keep the fragment and the notice inside the region that the user's own actions re-render.**
  The answer to an action then brings the new version and a hidden notice, so the user isn't told
  about their own change.
- **To update rows in place instead,** fetch them from a view of your own when the signal comes.
  Give the list a total order, or two reads of the same data differ, and leave a row alone while
  it has the focus, an open editor or a pressed mouse button.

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

## Replacing polling

`refresh()` replaces polling wherever code knows that something changed. Three things that a
poll covered without anyone noticing have no such moment:

- **text that depends on the time**, such as "taking longer than expected" after five minutes;
- **a worker that was killed**, and so never calls `refresh()`: the page would say "running"
  until it is reloaded;
- **progress written during an open transaction**, whose `refresh()` calls wait for the commit
  ([publishing.md](publishing.md#refreshtopic-str-using-str--none--none---none)).

For these, the template says after how many seconds its content stops being true, and a script
refreshes the fragment once at that moment:

```django
{# imports/_status.html #}
{% if job.running %}
  <p data-refresh-in="{{ next_look }}">
    {% if job.overdue %}Taking longer than expected{% else %}File {{ job.done }} of {{ job.total }}{% endif %}
  </p>
{% else %}
  <p>Finished</p>
{% endif %}
```

```js
// Once in the app's own JS: first paint and every swap.
htmx.onLoad((root) => {
  for (const el of root.querySelectorAll("[data-refresh-in]")) {
    setTimeout(() => {
      if (el.isConnected) htmx.trigger(el, "lf:refresh");
    }, Number(el.dataset.refreshIn) * 1000);
  }
});
```

`context()` chooses `next_look`: the seconds until the text changes, or `1` while progress comes
from inside a transaction. Each answer brings the next time or none, so the refreshes end with
the job. A publish still refreshes the fragment at once, and the timer of an element it replaced
does nothing. The refresh is one by hand, so it swaps even if `version()` is unchanged
([client.md](client.md#refreshing), "by hand").

**Why:** [`refresh()` is the only publishing call](../decisions/2026-11-07-refresh-is-the-only-publishing-call.md)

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

Such a button is replaced with the rest of the fragment, at a moment the user doesn't
choose. Give it an `id`, or place it next to the fragment
([forms and in-progress input](#forms-and-in-progress-input)).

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

The same rule, with no data-only fix: a refresh replaces whatever the user has typed,
opened, focused or half clicked inside the fragment. **Keep inside a fragment what the
server changes, and next to it what the user works with.**

The refresh needn't come from someone else. The user's own action publishes too, and when it
adds or removes a fragment, the new stream catches up on the last seconds and refreshes
again. So what a user opens right after their own click is the most likely to be lost.

**Forms.** A refresh erases what the user typed. So:

- don't put a form the user is editing inside a live fragment;
- if a fragment must contain one, mark each input `hx-preserve` (with an `id`) and accept
  that the input then never shows server changes;
- or render the editable part outside the fragment and make only the read-only part live.

**A refresh with nothing new.** The catch-up after a page load and a topic that covers more
than the fragment shows both refresh a fragment that hasn't changed. Give it a `version()`
([fragments.md](fragments.md#livefragment)), and the client leaves it alone, typed text and
focus included. A refresh that does bring something new still replaces it all. To put that off
while the user is typing, cancel the swap and ask again later:

```js
document.addEventListener("htmx:beforeSwap", (e) => {
  const el = e.detail.elt;  // the fragment that asked, not one around it
  const input = document.activeElement;
  if (!el.matches("[data-lf-fragment]") || !input.matches("input, textarea") || !el.contains(input)) return;
  if (!e.detail.shouldSwap) return;
  e.detail.shouldSwap = false;
  input.addEventListener("blur", () => htmx.trigger(el, "lf:refresh"), { once: true });
});
```

**Anything the user opens:** a delete confirmation, expanded details, a menu, an inline
editor. A refresh renders the fragment as the server knows it, which is closed. Open it in a
slot next to the fragment:

```django
<div id="card-dialog"></div>
{% live_fragment "board.live_cards" key=board.pk %}

{# in the list, inside the fragment #}
<button id="card-delete-{{ c.pk }}" hx-get="{% url 'card-delete' c.pk %}"
        hx-target="#card-dialog">Delete</button>
```

The confirmation's own form targets the slot too. Its view deletes the card and answers with
an empty body, which closes the confirmation, and the publish updates the list.

**Links and buttons.** Two things happen to one that a refresh replaces:

- **It loses the keyboard focus,** which falls back to `<body>`, so a keyboard user starts
  again at the top of the page. With an `id` that is unique on the page and the same in
  every render (`id="card-archive-{{ card.pk }}"`), htmx gives the focus back to the new
  element. Give one to every link and button inside a fragment.
- **It loses a click in progress.** When the refresh lands between press and release, the
  browser sends no click, and an `id` doesn't help. Place a control that matters next to the
  fragment ([pattern B](#pattern-b-a-live-container-with-live-items) shows the layout).

A morph swap would keep focus, scroll and input state; it is a possible later extension.

## Testing that fragments follow their topics

A fragment that misses a topic fails nowhere: the page is right when it loads and out of date
after the next change. The usual case is a list that shows the *name* of something edited on
another page. Verify mode finds it only if `version()` covers the name, and whoever forgot the
topic has often forgotten it there too. So test it from the outside: make each kind of edit, and
let every fragment that reads differently afterwards follow a topic that was published.

```python
FRAGMENTS = [(BoardCards, "1"), (CardDetail, "7")]  # every fragment, with a key from the fixtures
EDITS = [rename_card, move_card, rename_label]  # functions that post the app's real forms


def reads(client, fragment, key):
    return strip_tags(client.get(f"/_live/f/{fragment.name}/{key}/").content.decode())


def follows(user, fragment, key):
    request = RequestFactory().get("/")
    request.user = user
    shown = fragment(request, key)
    return set(shown.refresh_on()) if shown.allowed() else set()


@pytest.mark.parametrize("edit", EDITS)
def test_every_fragment_follows_what_it_shows(client, user, board, edit, django_capture_on_commit_callbacks):
    client.force_login(user)
    before = {f: (reads(client, *f), follows(user, *f)) for f in FRAGMENTS}
    with mock.patch.object(MemoryBackend, "publish") as publish:
        with django_capture_on_commit_callbacks(execute=True):
            edit(client)
    published = {call.args[0] for call in publish.call_args_list}
    missed = [f for f, (text, topics) in before.items() if reads(client, *f) != text and not topics & published]
    assert missed == []
```

The topics are read before the edit, as an open page's stream did. `strip_tags` leaves out the
wrapper's times and the CSRF token, and with them any change that shows only in an attribute. A
test like this found five of the seven gaps in an app with 40 fragments.

## Watching verify mode in production

[Verify mode](client.md#verify-mode) reports a stale fragment with `console.error`, in the
console of whoever has the page open, and doesn't count its checks. To know how often it
checked and what it found, an app adds three small pieces of its own: a middleware that
counts, a view that takes a report, and a script that sends it. An app whose error tracking
already records `console.error` in the browser needs only the first.

```python
# monitoring.py, in an app of yours
import logging
from http import HTTPStatus
from inspect import iscoroutinefunction

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.utils.decorators import sync_and_async_middleware
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

logger = logging.getLogger("live_fragment_checks")


def _count(request, response):
    # A fragment the refresh view answered. htmx names itself in every refresh; a check is a plain fetch.
    shown = response.status_code == HTTPStatus.OK and response.get("LF-Response") == "1"
    if shown and "HX-Request" not in request.headers:
        logger.info("checked %s", request.path)
    return response


@sync_and_async_middleware
def count_checks(get_response):
    if iscoroutinefunction(get_response):

        async def middleware(request):
            return _count(request, await get_response(request))

    else:

        def middleware(request):
            return _count(request, get_response(request))

    return middleware


@csrf_exempt  # sendBeacon can't send the token; all a forged request could do is write one line
@login_required
@require_POST
def report(request):
    text = request.body[:2000].decode(errors="replace")
    logger.error("reported by %s: %r", request.user, text)
    return HttpResponse(status=HTTPStatus.NO_CONTENT)
```

```js
// lf_report.js, a static file of yours: sends the client's own errors to the view above.
(() => {
  const url = document.currentScript.dataset.reportUrl;
  const error = console.error;
  console.error = (...args) => {
    error.apply(console, args);
    if (String(args[0]).startsWith("django-live-fragments:")) {
      navigator.sendBeacon(url, `${location.pathname}: ${args[0]}`);
    }
  };
})();
```

```django
{# in the base template's <head>, before the client, which may report as it starts #}
<script src="{% static 'lf_report.js' %}" data-report-url="{% url 'live-fragment-report' %}" defer></script>
{% live_fragments_js verify=True %}
```

Add `count_checks` to `MIDDLEWARE` and `report` to the URLs, and log `live_fragment_checks` at
`INFO` to somewhere that keeps it. The script is a file, not inline, so the page's
[Content Security Policy](../deployment.md#a-content-security-policy) can stay strict.

- **How many checks to expect:** at most one a minute per tab, only while the tab is visible,
  and only of fragments that define `version()`. 10,000 checks are about 167 hours of one
  visible tab.
- **What is counted:** every check the refresh view answered with the fragment, also one the
  client then discards because the stream dropped meanwhile, which only the client knows. A
  refresh URL opened by hand counts too.
- **What to do with a report:** find the write that changed the fragment. If it didn't call
  `refresh()`, as `QuerySet.update()`, `bulk_create()` and raw SQL don't, the app has the bug.
  If it did, and no failed publish is in the log
  ([deployment.md](../deployment.md#log-lines-to-act-on)), the package has it.
- **Who can report:** only someone logged in. The report of a visitor who isn't is refused and
  lost, and a public view that writes to the log would need a rate limit first.

The script sends each error of the client, not only verify mode's: refs the stream dropped or
the client left out of its URL show there too ([client.md](client.md#subscribing)).

**Why:** [verify mode](../decisions/2026-11-07-verify-mode.md)
