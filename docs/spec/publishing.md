# Publishing

## `refresh(topic: str, using: str | None = None) -> None`

`refresh()` is the only publishing call, and **it sends nothing when called**: it asks
Django to send once the current transaction commits. In outline:

```python
def refresh(topic, using=None):
    commit = _current_commit(using)  # what this commit has sent, shared by its calls
    transaction.on_commit(lambda: commit.publish(topic), using=using, robust=True)
```

The publish logs its failures itself because `robust=True` alone logs them on
`django.db.backends.base`, naming the lambda instead of the topic. `robust=True` stays as
the backstop for anything the `except` doesn't reach.

| Where `refresh()` is called | What happens |
|---|---|
| With a `topic` that isn't a `str` | `TypeError`, raised by the call itself, so the traceback names the caller; nothing is scheduled |
| Inside `transaction.atomic()`, or in a request with `ATOMIC_REQUESTS = True` | sent **after the outermost transaction commits** |
| The transaction rolls back (an exception, or `set_rollback`) | nothing is sent |
| No transaction is open (autocommit: a script, a webhook, a Celery task) | sent **immediately**, since every query has already committed |
| Several times for one topic in one transaction | sent **once** per commit, so code may call it for every row it writes. A call in a savepoint that rolled back counts for nothing |
| The send fails (the bus is down), or gets no reply within `PUBLISH_TIMEOUT` (the bus is stalled) | logged at `ERROR` on the `django_live_fragments` logger, naming the topic; the request still completes, delayed by at most `PUBLISH_TIMEOUT` per publish ([backends.md](backends.md#pubsubbackend-and-its-client-libraries)) |

**After commit**, because a browser told earlier would re-fetch before the new row is
visible, render the *old* state, and never be told again.

**Progress inside a transaction doesn't show.** A job that does all its work in one transaction
and keeps "file 3 of 12" outside the database, in Redis, has every `refresh()` sent together at
the end. Show such progress with a timed refresh
([recipes.md](recipes.md#replacing-polling)).

**A failed send never fails the request:** the write stands and the failure is logged.

- If the bus was down for everyone, every worker's listener reconnects and sends
  `refresh-all` ([stream.md](stream.md#stream-lifecycle)), so pages recover.
- If only the *publisher* was cut off, open pages stay stale until the topic is published
  again or the page reloads. That is the accepted cost, and the `ERROR` line is how an
  operator sees it.

**Other details:**

- `using` names a database other than `default` whose commit to wait for; it's passed to
  `on_commit`.
- From async code: `await sync_to_async(refresh)(topic)`. With no transaction open, the
  publish runs at once, and it's a blocking network call.
- While the bus is stalled, each topic waits out its deadline, so a transaction that
  refreshes five topics delays its request by up to five times `PUBLISH_TIMEOUT`. The total is
  bounded too: once failed publishes have held a commit for twice `LIVENESS_INTERVAL` with
  none succeeding in between, its remaining topics are not tried, and each is logged like a
  failed send. So a commit waits at most 22 s. A bus stalled for that long makes every
  worker's listener reconnect ([backends.md](backends.md#pubsubbackend-and-its-client-libraries)),
  which refreshes every page.
- In tests, pytest-django's default `django_db` never commits, so the callback never runs.
  Use `django_capture_on_commit_callbacks(execute=True)`.
- In `DEBUG`, the in-memory backend logs a publish that reached no subscriber, which
  exposes a topic nobody lists ([backends.md](backends.md#the-two-backends)).

**Why:** [`refresh()` is the only publishing call](../decisions/2026-11-07-refresh-is-the-only-publishing-call.md), [topics are plain strings](../decisions/2026-11-07-topics-are-plain-strings.md)

## Publish where the change happens

`refresh()` follows a **business event** ("a message was posted", "a card moved"), not a
row write. It belongs in the code that handles the event: a service function, or the view
where there is no service layer.

```python
# board/services.py
def move_card(card, to_board):
    from_board = card.board
    with transaction.atomic():
        card.board = to_board
        card.save(update_fields=["board"])
        refresh(board_cards(from_board.pk))
        refresh(board_cards(to_board.pk))
```

The function knows the intent, so both topics are right; the calls sit inside the
transaction `on_commit` waits for; and a test of `move_card` can assert what was
published, by patching `refresh` where the service imports it
(`mock.patch("board.services.refresh")`) and checking its calls. This is the recommended
pattern. The package ships no signal receivers and no
model hooks.

**Why:** [`refresh()` is the only publishing call](../decisions/2026-11-07-refresh-is-the-only-publishing-call.md)

### The Django admin

The admin needs no signals either. Override its hooks:

```python
class CardAdmin(admin.ModelAdmin):
    def save_model(self, request, obj, form, change):
        old_board_id = form.initial.get("board")  # None when adding
        super().save_model(request, obj, form, change)
        refresh(board_cards(obj.board_id))
        if old_board_id and old_board_id != obj.board_id:  # a move: the old board lost it
            refresh(board_cards(old_board_id))

    def delete_model(self, request, obj):
        board_id = obj.board_id
        super().delete_model(request, obj)
        refresh(board_cards(board_id))

    def delete_queryset(self, request, queryset):  # the "delete selected" action
        board_ids = set(queryset.values_list("board_id", flat=True))
        super().delete_queryset(request, queryset)
        for board_id in board_ids:
            refresh(board_cards(board_id))
```

`delete_queryset` publishes once per board; a `post_delete` signal would fire once per
object.

### Signals, as the last resort

Signals are for writes from code you don't control, such as a third-party app saving your
models:

```python
@receiver([post_save, post_delete], sender=Message)
def _refresh_room(sender, instance, raw=False, **kwargs):
    if not raw:  # skip fixtures (loaddata)
        refresh(room_messages(instance.room_id))
```

What they cost:

- **They see rows, not intent.** `post_save` knows only the card's new `board_id`, so it
  can't publish the board the card left.
- **They miss whole classes of writes:** `QuerySet.update()`, `bulk_create()`,
  `bulk_update()` and raw SQL.
- **They fire on every save:** fixtures, data migrations, scripts and tests.
- **A `post_delete` receiver disables Django's fast-path bulk delete** for its model.
