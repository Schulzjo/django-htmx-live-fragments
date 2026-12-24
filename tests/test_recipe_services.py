"""The test project's board, as docs/spec/recipes.md#live-lists builds it: the services that
publish each business event, and a list whose filter and page live in its key.

The board's modules are imported inside each test, so that a missing one fails that test.
"""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.db import transaction
from django.template import engines
from django.test import Client
from django.test import RequestFactory
from django.test import override_settings

from django_live_fragments import backends
from tests.backends import RecordingBackend

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    Capture = Callable[..., AbstractContextManager[list[Callable[[], object]]]]

SERVICES = "recipes.md#the-services-for-a-list"
FILTERED = "recipes.md#filtered-sorted-and-paginated-lists"
PATTERN_A = "recipes.md#pattern-a-the-list-is-one-fragment"
PATTERN_B = "recipes.md#pattern-b-a-live-container-with-live-items"

# A card as the list shows it: its own fragment's content (board/_card.html).
SHOWN = re.compile(r'<span class="card">([^<]*)</span>')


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


@pytest.fixture
def decoys() -> None:
    """A board and three cards made first, so that no board a test makes shares its pk with a
    card it makes: a topic built from the wrong model's id then names another row."""
    spare = board("decoy")
    for n in range(3):
        card(spare, f"decoy {n}")


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db
def test_create_card_publishes_its_boards_membership(decoys: None) -> None:
    from tests.project.board import services
    from tests.project.board.topics import board_cards

    todo = board("todo")

    with mock.patch("tests.project.board.services.refresh") as refresh:
        new = services.create_card(todo, title="write the spec", position=3)

    assert refresh.call_args_list == [mock.call(board_cards(todo.pk))]
    assert list(todo.cards.values_list("pk", "title", "position")) == [(new.pk, "write the spec", 3)]


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db
def test_delete_card_publishes_the_board_it_was_on(decoys: None) -> None:
    from tests.project.board import services
    from tests.project.board.topics import board_cards

    todo, other = board("todo"), board("other")
    gone, kept = card(todo, "gone"), card(todo, "kept")
    card(other, "elsewhere")

    with mock.patch("tests.project.board.services.refresh") as refresh:
        services.delete_card(gone)

    assert refresh.call_args_list == [mock.call(board_cards(todo.pk))]
    assert list(todo.cards.values_list("pk", flat=True)) == [kept.pk]


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db
def test_a_content_edit_publishes_only_the_cards_content(decoys: None) -> None:
    from tests.project.board import services
    from tests.project.board.models import Card
    from tests.project.board.topics import card_content

    todo = board("todo")
    edited = card(todo, "before", position=1)

    with mock.patch("tests.project.board.services.refresh") as refresh:
        services.edit_card(edited, title="after")

    assert refresh.call_args_list == [mock.call(card_content(edited.pk))]
    assert Card.objects.get(pk=edited.pk).title == "after"


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db
@pytest.mark.parametrize(("field", "value"), [("position", 9), ("status", "done")])
def test_an_edit_of_a_field_the_list_sorts_or_filters_on_also_publishes_the_board(
    decoys: None, field: str, value: object
) -> None:
    from tests.project.board import services
    from tests.project.board.models import Card
    from tests.project.board.topics import board_cards
    from tests.project.board.topics import card_content

    todo = board("todo")
    edited = card(todo, "card", position=1, status="open")

    with mock.patch("tests.project.board.services.refresh") as refresh:
        services.edit_card(edited, **{field: value})

    assert refresh.call_args_list == [mock.call(card_content(edited.pk)), mock.call(board_cards(todo.pk))]
    assert getattr(Card.objects.get(pk=edited.pk), field) == value


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db
def test_move_card_publishes_the_old_board_and_the_new(decoys: None) -> None:
    from tests.project.board import services
    from tests.project.board.models import Card
    from tests.project.board.topics import board_cards

    todo, done = board("todo"), board("done")
    moved = card(todo, "moved")

    with mock.patch("tests.project.board.services.refresh") as refresh:
        services.move_card(moved, done)

    assert refresh.call_args_list == [mock.call(board_cards(todo.pk)), mock.call(board_cards(done.pk))]
    assert Card.objects.get(pk=moved.pk).board_id == done.pk


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db
def test_the_services_publish_once_their_transaction_commits(
    decoys: None, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    from tests.project.board import services
    from tests.project.board.topics import board_cards
    from tests.project.board.topics import card_content

    todo, done = board("todo"), board("done")

    # One commit per service, as in a request: one commit sends each topic once.
    with django_capture_on_commit_callbacks(execute=True):
        new = services.create_card(todo, title="new")
    with django_capture_on_commit_callbacks(execute=True):
        services.edit_card(new, title="renamed")
    with django_capture_on_commit_callbacks(execute=True):
        services.edit_card(new, status="done")
    with django_capture_on_commit_callbacks(execute=True):
        services.move_card(new, done)
    pk = new.pk
    with django_capture_on_commit_callbacks(execute=True):
        services.delete_card(new)

    assert recording.published == [
        board_cards(todo.pk),
        card_content(pk),
        card_content(pk),
        board_cards(todo.pk),
        board_cards(todo.pk),
        board_cards(done.pk),
        board_cards(done.pk),
    ]


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db(transaction=True)
def test_a_service_publishes_nothing_when_its_transaction_rolls_back(recording: RecordingBackend) -> None:
    from tests.project.board import services
    from tests.project.board.models import Card

    todo, done = board("todo"), board("done")
    moved = card(todo, "moved")

    with transaction.atomic():
        services.move_card(moved, done)
        transaction.set_rollback(True)
    # A write that fails: the save names a field the card doesn't have.
    with pytest.raises(ValueError, match="do not exist"):
        services.edit_card(Card.objects.get(pk=moved.pk), title="never", missing="field")

    assert recording.published == []
    assert Card.objects.get(pk=moved.pk).board_id == todo.pk
    assert Card.objects.get(pk=moved.pk).title == "moved"


@pytest.mark.spec(SERVICES)
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("service", ["create", "edit", "delete", "move"])
def test_a_failing_write_outside_any_transaction_publishes_nothing(recording: RecordingBackend, service: str) -> None:
    from tests.project.board import services
    from tests.project.board.models import Card

    todo, done = board("todo"), board("done")
    one = card(todo, "one")
    calls: dict[str, Callable[[], object]] = {
        "create": lambda: services.create_card(todo, title="new"),
        "edit": lambda: services.edit_card(one, status="done"),
        "delete": lambda: services.delete_card(one),
        "move": lambda: services.move_card(one, done),
    }
    # With no transaction open, a refresh() reached before the write would publish at once.
    method = "delete" if service == "delete" else "save"
    with mock.patch.object(Card, method, side_effect=IntegrityError("refused")), pytest.raises(IntegrityError):
        calls[service]()

    assert recording.published == []


@pytest.mark.spec(PATTERN_A)
@pytest.mark.django_db
@pytest.mark.parametrize(("field", "value"), [("title", "after"), ("position", 9)])
def test_a_pattern_a_edit_also_publishes_the_board(decoys: None, field: str, value: object) -> None:
    """In pattern A the list renders the cards' content, so its edit publishes the board's
    membership topic for any field, once."""
    from tests.project.board import services
    from tests.project.board.models import Card
    from tests.project.board.topics import board_cards
    from tests.project.board.topics import card_content

    todo = board("todo")
    edited = card(todo, "before", position=1)

    with mock.patch("tests.project.board.services.refresh") as refresh:
        services.edit_listed_card(edited, **{field: value})

    assert refresh.call_args_list == [mock.call(card_content(edited.pk)), mock.call(board_cards(todo.pk))]
    assert getattr(Card.objects.get(pk=edited.pk), field) == value


@pytest.mark.spec(PATTERN_A)
@pytest.mark.django_db
def test_a_pattern_a_edit_publishes_once_its_transaction_commits(
    decoys: None, recording: RecordingBackend, django_capture_on_commit_callbacks: Capture
) -> None:
    from tests.project.board import services
    from tests.project.board.topics import board_cards
    from tests.project.board.topics import card_content

    todo = board("todo")
    edited = card(todo, "before")

    with django_capture_on_commit_callbacks(execute=True):
        services.edit_listed_card(edited, title="after")
        assert recording.published == []

    assert recording.published == [card_content(edited.pk), board_cards(todo.pk)]


@pytest.mark.spec(PATTERN_A)
@pytest.mark.django_db(transaction=True)
def test_a_pattern_a_edit_publishes_nothing_when_it_rolls_back(recording: RecordingBackend) -> None:
    from tests.project.board import services
    from tests.project.board.models import Card

    todo = board("todo")
    edited = card(todo, "before")

    with transaction.atomic():
        services.edit_listed_card(edited, title="rolled back")
        transaction.set_rollback(True)
    # With no transaction open, a refresh() reached before the write would publish at once.
    with mock.patch.object(Card, "save", side_effect=IntegrityError("refused")), pytest.raises(IntegrityError):
        services.edit_listed_card(Card.objects.get(pk=edited.pk), title="refused")

    assert recording.published == []
    assert Card.objects.get(pk=edited.pk).title == "before"


@pytest.mark.spec(PATTERN_A)
@pytest.mark.spec(PATTERN_B)
@pytest.mark.django_db
@pytest.mark.parametrize("container", ["board.cards", "board.live_cards", "board.card_table"])
@pytest.mark.parametrize("cards", [1, 5])
def test_a_list_renders_with_one_batch_query(
    alice: User,
    rf: RequestFactory,
    django_assert_num_queries: Callable[..., AbstractContextManager[object]],
    container: str,
    cards: int,
) -> None:
    """Seeded with its board, a list's first paint is one query for all its cards, and each
    live item is seeded from it: none queries its own card."""
    todo = board("todo")
    todo.members.add(alice)
    titles = [f"card {n}" for n in range(cards)]
    for position, title in enumerate(titles):
        card(todo, title, position)
    request = rf.get("/")
    request.user = alice
    template = engines["django"].from_string(
        "{% load live_fragments %}{% live_fragment name key=board.pk board=board %}"
    )

    with django_assert_num_queries(1):
        html = template.render({"name": container, "board": todo}, request)

    assert re.findall(r'class="card">([^<]*)<', html) == titles


@pytest.fixture
def alice() -> User:
    return User.objects.create_user("alice")


@pytest.fixture
def lists(alice: User) -> Any:
    """A board of six cards, created out of position order, next to another board of alice's
    whose card would come first if the list ignored the board."""
    todo, other = board("todo"), board("other")
    todo.members.add(alice)
    other.members.add(alice)
    card(other, "elsewhere", position=0)
    for title, position, status in [
        ("f", 6, "open"),
        ("c", 3, "open"),
        ("e", 5, "done"),
        ("a", 1, "open"),
        ("d", 4, "open"),
        ("b", 2, "done"),
    ]:
        card(todo, title, position, status)
    return todo


def shown(html: str) -> list[str]:
    return SHOWN.findall(html)


def refreshed(alice: User, key: str, query: str = "") -> list[str]:
    client = Client()
    client.force_login(alice)
    response = client.get(f"/_live/f/board.card_list/{key}/{query}")
    assert response.status_code == HTTPStatus.OK
    return shown(response.content.decode())


@pytest.mark.spec(FILTERED)
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("view", "number", "titles"),
    [
        ("open", 1, ["a", "c"]),
        ("open", 2, ["d", "f"]),
        ("done", 1, ["b", "e"]),
        ("done", 2, []),
        ("all", 1, ["a", "b"]),
        ("all", 2, ["c", "d"]),
    ],
)
def test_a_lists_filter_and_page_come_from_its_key(
    alice: User, lists: Any, view: str, number: int, titles: list[str]
) -> None:
    assert refreshed(alice, f"{lists.pk}-{view}-p{number}") == titles


@pytest.mark.spec(FILTERED)
@pytest.mark.django_db
def test_a_lists_refresh_ignores_the_pages_query_string(alice: User, lists: Any, rf: RequestFactory) -> None:
    key = f"{lists.pk}-open-p2"
    request = rf.get("/", {"status": "done", "page": "1", "p": "1"})
    request.user = alice
    template = engines["django"].from_string('{% load live_fragments %}{% live_fragment "board.card_list" key=key %}')
    first_paint = template.render({"key": key}, request)

    assert shown(first_paint) == ["d", "f"]
    assert refreshed(alice, key, "?status=done&page=1&p=1&view=all") == ["d", "f"]


@pytest.mark.spec(PATTERN_B)
@pytest.mark.django_db
@pytest.mark.parametrize("cards", [1, 5])
def test_the_ids_read_once_per_request_check_any_number_of_cards(
    alice: User,
    rf: RequestFactory,
    django_assert_num_queries: Callable[..., AbstractContextManager[object]],
    cards: int,
) -> None:
    """What a connect runs for each card, on the one request its fragments share
    (stream.md#the-stream-view): one query in all, where `board.card` takes one per card."""
    from tests.project.board.fragments import BoardCard
    from tests.project.board.fragments import PanelCard
    from tests.project.board.topics import card_content

    todo, private = board("todo"), board("private")
    todo.members.add(alice)
    mine = [card(todo, f"card {n}").pk for n in range(cards)]
    hidden = card(private, "hidden").pk

    def topics(cls: Any) -> list[str]:
        request = rf.get("/")
        request.user = alice
        built = [cls(request, str(pk)) for pk in [*mine, hidden]]
        return [topic for fragment in built if fragment.allowed() for topic in fragment.refresh_on()]

    with django_assert_num_queries(1):
        assert topics(PanelCard) == [card_content(pk) for pk in mine]
    with django_assert_num_queries(cards + 1):
        assert topics(BoardCard) == [card_content(pk) for pk in mine]


@pytest.mark.spec(PATTERN_B)
@pytest.mark.django_db
def test_a_panel_card_of_another_user_is_a_403_and_without_its_key_a_404(alice: User, client: Client) -> None:
    todo, private = board("todo"), board("private")
    todo.members.add(alice)
    mine, hidden = card(todo, "mine").pk, card(private, "hidden").pk
    client.force_login(alice)

    answers = [client.get(f"/_live/f/board.panel_card/{key}").status_code for key in (f"{mine}/", f"{hidden}/", "")]

    assert answers == [HTTPStatus.OK, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND]
