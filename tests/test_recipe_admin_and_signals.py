"""The board's other writers, as docs/spec/publishing.md shows them: the recipe's `CardAdmin`,
driven through Django's own admin views, and the last-resort signal receiver, with what it
can't see.

The board's modules are imported inside each test, so that a missing one fails that test.
"""

from __future__ import annotations

import importlib
import json
import sys
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.db import transaction
from django.db.models.deletion import Collector
from django.db.models.signals import post_delete
from django.db.models.signals import post_save
from django.test import Client
from django.test import override_settings
from django.urls import reverse

from django_live_fragments import backends
from tests.backends import RecordingBackend

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from contextlib import AbstractContextManager
    from pathlib import Path

    Capture = Callable[..., AbstractContextManager[list[Callable[[], object]]]]

ADMIN = "publishing.md#the-django-admin"
SIGNALS = "publishing.md#signals-as-the-last-resort"


@pytest.fixture
def recording() -> Iterator[RecordingBackend]:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.RecordingBackend"}):
        backend = backends.get_backend()
        assert isinstance(backend, RecordingBackend)
        yield backend


def board(name: str) -> Any:
    from tests.project.board.models import Board

    return Board.objects.create(name=name)


def card(on: Any, title: str, position: int = 0, status: str = "open") -> Any:
    return on.cards.create(title=title, position=position, status=status)


def topic(board_pk: int) -> str:
    from tests.project.board.topics import board_cards

    return board_cards(board_pk)


@pytest.fixture
def decoys() -> None:
    """A board and three cards made first, so that no board a test makes shares its pk with a
    card it makes: a topic built from the card's id then names another board."""
    spare = board("decoy")
    for n in range(3):
        card(spare, f"decoy {n}")


# --- The Django admin ---


@pytest.fixture
def admin_client(db: None) -> Client:
    client = Client()
    client.force_login(User.objects.create_superuser("admin", "admin@example.com", "pw"))
    return client


def card_form(on: Any, title: str, position: int = 0, status: str = "open") -> dict[str, Any]:
    return {"board": on.pk, "title": title, "position": position, "status": status}


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db
def test_adding_a_card_in_the_admin_publishes_its_board(
    decoys: None, admin_client: Client, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    todo = board("todo")

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse("admin:board_card_add"), card_form(todo, "new"))

    assert response.status_code == HTTPStatus.FOUND
    assert list(todo.cards.values_list("title", flat=True)) == ["new"]
    assert recording.published == [topic(todo.pk)]


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db
def test_changing_a_card_in_the_admin_publishes_its_board(
    decoys: None, admin_client: Client, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    todo = board("todo")
    edited = card(todo, "old title")

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse("admin:board_card_change", args=[edited.pk]), card_form(todo, "new title"))

    assert response.status_code == HTTPStatus.FOUND
    edited.refresh_from_db()
    assert (edited.board_id, edited.title) == (todo.pk, "new title")
    assert recording.published == [topic(todo.pk)]


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db
def test_moving_a_card_in_the_admin_publishes_the_old_board_and_the_new(
    decoys: None, admin_client: Client, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    todo, done = board("todo"), board("done")
    moved = card(todo, "moved")

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse("admin:board_card_change", args=[moved.pk]), card_form(done, "moved"))

    assert response.status_code == HTTPStatus.FOUND
    moved.refresh_from_db()
    assert moved.board_id == done.pk
    # The form has already set the new board on the card when `save_model` runs: the old
    # one comes only from the form's initial data.
    assert recording.published == [topic(done.pk), topic(todo.pk)]


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db
def test_deleting_a_card_in_the_admin_publishes_its_board(
    decoys: None, admin_client: Client, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    todo = board("todo")
    gone = card(todo, "gone")

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse("admin:board_card_delete", args=[gone.pk]), {"post": "yes"})

    assert response.status_code == HTTPStatus.FOUND
    assert not todo.cards.exists()
    assert recording.published == [topic(todo.pk)]


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db
def test_delete_selected_publishes_once_per_board(
    decoys: None, admin_client: Client, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    todo, done, kept = board("todo"), board("done"), board("kept")
    selected = [card(todo, "a").pk, card(todo, "b").pk, card(done, "c").pk]
    card(kept, "not selected")

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(
            reverse("admin:board_card_changelist"),
            {"action": "delete_selected", "_selected_action": selected, "post": "yes"},
        )

    assert response.status_code == HTTPStatus.FOUND
    assert not todo.cards.exists()
    assert not done.cards.exists()
    assert kept.cards.count() == 1
    # Once per board, in no particular order: two cards on `todo` publish it once.
    assert sorted(recording.published) == sorted([topic(todo.pk), topic(done.pk)])


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db(transaction=True)
def test_an_admin_save_that_rolls_back_publishes_nothing(admin_client: Client, recording: RecordingBackend) -> None:
    from tests.project.board.admin import CardAdmin

    todo, done = board("todo"), board("done")
    moved = card(todo, "moved")

    # The admin logs the change after `save_model`, inside the same transaction.
    with (
        mock.patch.object(CardAdmin, "log_change", side_effect=RuntimeError("the log failed")),
        pytest.raises(RuntimeError, match="the log failed"),
    ):
        admin_client.post(reverse("admin:board_card_change", args=[moved.pk]), card_form(done, "renamed"))

    moved.refresh_from_db()
    assert (moved.board_id, moved.title) == (todo.pk, "moved")
    assert recording.published == []


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db(transaction=True)
def test_an_admin_delete_that_rolls_back_publishes_nothing(admin_client: Client, recording: RecordingBackend) -> None:
    from tests.project.board.admin import CardAdmin

    todo = board("todo")
    kept = card(todo, "kept")

    # The delete view answers after `delete_model`, inside the same transaction.
    with (
        mock.patch.object(CardAdmin, "response_delete", side_effect=RuntimeError("the answer failed")),
        pytest.raises(RuntimeError, match="the answer failed"),
    ):
        admin_client.post(reverse("admin:board_card_delete", args=[kept.pk]), {"post": "yes"})

    assert list(todo.cards.values_list("pk", flat=True)) == [kept.pk]
    assert recording.published == []


@pytest.mark.spec(ADMIN)
@pytest.mark.django_db(transaction=True)
def test_delete_selected_that_rolls_back_publishes_nothing(
    admin_client: Client, recording: RecordingBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.project.board.admin import CardAdmin

    todo, done = board("todo"), board("done")
    selected = [card(todo, "a").pk, card(done, "b").pk]
    # The admin runs an action outside any transaction of its own; with ATOMIC_REQUESTS the
    # request's transaction holds the action's publishes until it commits.
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)  # noqa: FBT003

    with (
        mock.patch.object(CardAdmin, "message_user", side_effect=RuntimeError("the message failed")),
        pytest.raises(RuntimeError, match="the message failed"),
    ):
        admin_client.post(
            reverse("admin:board_card_changelist"),
            {"action": "delete_selected", "_selected_action": selected, "post": "yes"},
        )

    assert [*todo.cards.values_list("pk", flat=True), *done.cards.values_list("pk", flat=True)] == selected
    assert recording.published == []


# --- Signals, as the last resort ---


@pytest.fixture
def receiver() -> Iterator[Any]:
    """The board's receiver, connected as its module declares it for this test only: the
    services publish themselves, and a receiver connected for every test would double them."""
    from tests.project.board.models import Card

    name = "tests.project.board.signals"
    signals = importlib.reload(sys.modules[name]) if name in sys.modules else importlib.import_module(name)
    yield signals
    post_save.disconnect(signals.refresh_board, sender=Card)
    post_delete.disconnect(signals.refresh_board, sender=Card)


@pytest.mark.spec(SIGNALS)
@pytest.mark.django_db
def test_the_receiver_publishes_a_save_from_code_that_calls_no_service(
    decoys: None, receiver: Any, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    from tests.project.board.models import Card

    todo = board("todo")

    with django_capture_on_commit_callbacks(execute=True):
        saved = Card.objects.create(board=todo, title="saved")
    assert recording.published == [topic(todo.pk)]

    with django_capture_on_commit_callbacks(execute=True):
        saved.title = "edited"
        saved.save()
    assert recording.published == [topic(todo.pk)] * 2

    with django_capture_on_commit_callbacks(execute=True):
        saved.delete()
    assert recording.published == [topic(todo.pk)] * 3


@pytest.mark.spec(SIGNALS)
@pytest.mark.django_db
def test_the_receiver_skips_raw_saves(
    decoys: None,
    receiver: Any,
    recording: RecordingBackend,
    django_capture_on_commit_callbacks: Capture,
    tmp_path: Path,
) -> None:
    from tests.project.board.models import Card

    todo = board("todo")
    fixture = tmp_path / "cards.json"
    fields = {"board": todo.pk, "title": "loaded", "position": 0, "status": "open"}
    fixture.write_text(json.dumps([{"model": "board.card", "pk": 9001, "fields": fields}]), encoding="utf-8")

    with django_capture_on_commit_callbacks(execute=True):
        call_command("loaddata", str(fixture), verbosity=0)
    assert Card.objects.get(pk=9001).title == "loaded"
    assert recording.published == []

    with django_capture_on_commit_callbacks(execute=True):
        Card.objects.get(pk=9001).save()  # the same card, saved by code: the receiver is there
    assert recording.published == [topic(todo.pk)]


def _update(cards: Any, on: Any) -> None:
    cards.filter(board=on).update(title="updated")


def _bulk_create(cards: Any, on: Any) -> None:
    cards.bulk_create([cards.model(board=on, title="bulk")])


def _bulk_update(cards: Any, on: Any) -> None:
    rows = list(cards.filter(board=on))
    for row in rows:
        row.title = "bulk updated"
    cards.bulk_update(rows, ["title"])


def _raw_sql(cards: Any, on: Any) -> None:
    with connection.cursor() as cursor:
        cursor.execute("UPDATE board_card SET title = %s WHERE board_id = %s", ["raw", on.pk])


@pytest.mark.spec(SIGNALS)
@pytest.mark.django_db
@pytest.mark.parametrize(
    "write", [_update, _bulk_create, _bulk_update, _raw_sql], ids=["update", "bulk_create", "bulk_update", "raw_sql"]
)
def test_the_receiver_misses_update_bulk_create_bulk_update_and_raw_sql(
    write: Callable[[Any, Any], None],
    decoys: None,
    receiver: Any,
    recording: RecordingBackend,
    django_capture_on_commit_callbacks: Capture,
) -> None:
    from tests.project.board.models import Card

    todo = board("todo")
    existing = card(todo, "existing")
    before = list(Card.objects.filter(board=todo).values_list("pk", "title"))

    with django_capture_on_commit_callbacks(execute=True):
        write(Card.objects, todo)
    assert list(Card.objects.filter(board=todo).values_list("pk", "title")) != before  # the write happened
    assert recording.published == []

    with django_capture_on_commit_callbacks(execute=True):
        existing.save()
    assert recording.published == [topic(todo.pk)]


@pytest.mark.spec(SIGNALS)
@pytest.mark.django_db
def test_the_receiver_sees_only_the_board_a_card_is_on_now(
    decoys: None, receiver: Any, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    todo, done = board("todo"), board("done")
    moved = card(todo, "moved")

    with django_capture_on_commit_callbacks(execute=True):
        moved.board = done
        moved.save()

    # `todo` lost the card and nobody tells its viewers: what `move_card` exists for.
    assert recording.published == [topic(done.pk)]


@pytest.mark.spec(SIGNALS)
@pytest.mark.django_db
def test_the_receiver_publishes_once_per_card_a_queryset_delete_removes(
    decoys: None, receiver: Any, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    from tests.project.board.models import Card

    todo = board("todo")
    cards = [card(todo, "a"), card(todo, "b")]

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        Card.objects.filter(board=todo).delete()

    # The receiver runs once per card; the commit sends the board's topic once.
    assert not todo.cards.exists()
    assert len(callbacks) == len(cards)
    assert recording.published == [topic(todo.pk)]


@pytest.mark.spec(SIGNALS)
@pytest.mark.django_db
def test_a_post_delete_receiver_turns_off_the_fast_path_delete(receiver: Any) -> None:
    from tests.project.board.models import Card

    assert not Collector(using="default").can_fast_delete(Card.objects.all())

    post_delete.disconnect(receiver.refresh_board, sender=Card)
    assert Collector(using="default").can_fast_delete(Card.objects.all())


@pytest.mark.spec(SIGNALS)
@pytest.mark.django_db(transaction=True)
def test_a_save_the_receiver_saw_publishes_nothing_when_rolled_back(receiver: Any, recording: RecordingBackend) -> None:
    from tests.project.board.models import Card

    todo = board("todo")

    with transaction.atomic():
        Card.objects.create(board=todo, title="rolled back")
        transaction.set_rollback(True)
    assert not todo.cards.exists()
    assert recording.published == []

    Card.objects.create(board=todo, title="kept")  # autocommit: published at once
    assert recording.published == [topic(todo.pk)]
