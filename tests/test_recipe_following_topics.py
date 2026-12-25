"""The recipe of docs/spec/recipes.md#testing-that-fragments-follow-their-topics, run against
the test project's board: `reads`, `follows` and the check as the recipe prints them, with the
board's fragments and edits that post its real forms.

The board's modules are imported inside each function, so that a missing one fails that test.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.test import RequestFactory
from django.utils.html import strip_tags

from django_live_fragments.backends.memory import MemoryBackend

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    Capture = Callable[..., AbstractContextManager[list[Callable[[], object]]]]

RECIPE = "recipes.md#testing-that-fragments-follow-their-topics"


def reads(client: Client, fragment: Any, key: str) -> str:
    return strip_tags(client.get(f"/_live/f/{fragment.name}/{key}/").content.decode())


def follows(user: User, fragment: Any, key: str) -> set[str]:
    request = RequestFactory().get("/")
    request.user = user
    shown = fragment(request, key)
    return set(shown.refresh_on()) if shown.allowed() else set()


@pytest.fixture
def user(db: None) -> User:
    return User.objects.create_user("ann")


@pytest.fixture
def board(user: User) -> dict[str, Any]:
    """Two boards of the user, one card on the first; the fragments with their keys."""
    from tests.project.board import fragments as f
    from tests.project.board.models import Board

    first, second = Board.objects.create(name="first"), Board.objects.create(name="second")
    for one in (first, second):
        one.members.add(user)
    card = first.cards.create(title="draft", position=0, status="open")
    return {
        "card": card,
        "to": second,
        "fragments": [(f.BoardCards, str(first.pk)), (f.BoardCards, str(second.pk)), (f.BoardCard, str(card.pk))],
    }


def rename_card(client: Client, board: dict[str, Any]) -> None:
    response = client.post(f"/cards/{board['card'].pk}/edit/", {"title": "final", "pattern": "a"})
    assert response.content == b"edited"


def move_card(client: Client, board: dict[str, Any]) -> None:
    response = client.post(f"/cards/{board['card'].pk}/move/", {"board": board["to"].pk})
    assert response.content == b"moved"


EDITS = [rename_card, move_card]


def check(client: Client, user: User, board: dict[str, Any], edit: Any, capture: Capture) -> None:
    client.force_login(user)
    before = {f: (reads(client, *f), follows(user, *f)) for f in board["fragments"]}
    with mock.patch.object(MemoryBackend, "publish") as publish, capture(execute=True):
        edit(client, board)
    published = {call.args[0] for call in publish.call_args_list}
    missed = [f for f, (text, topics) in before.items() if reads(client, *f) != text and not topics & published]
    assert missed == []


@pytest.mark.spec(RECIPE)
@pytest.mark.parametrize("edit", EDITS)
def test_every_fragment_follows_what_it_shows(
    client: Client, user: User, board: dict[str, Any], edit: Any, django_capture_on_commit_callbacks: Capture
) -> None:
    check(client, user, board, edit, django_capture_on_commit_callbacks)


@pytest.mark.spec(RECIPE)
def test_every_edit_changes_what_a_fragment_shows(
    client: Client, user: User, board: dict[str, Any], django_capture_on_commit_callbacks: Capture
) -> None:
    """Each edit changes the text of some fragment: otherwise the check above has nothing to miss."""
    client.force_login(user)
    for edit in EDITS:
        before = [reads(client, *f) for f in board["fragments"]]
        with django_capture_on_commit_callbacks(execute=True):
            edit(client, board)
        assert before != [reads(client, *f) for f in board["fragments"]], edit.__name__


@pytest.mark.spec(RECIPE)
@pytest.mark.parametrize("edit", EDITS)
def test_a_fragment_missing_a_topic_fails_and_is_named(
    client: Client, user: User, board: dict[str, Any], edit: Any, django_capture_on_commit_callbacks: Capture
) -> None:
    from tests.project.board.fragments import BoardCards

    with mock.patch.object(BoardCards, "refresh_on", return_value=[]), pytest.raises(AssertionError) as failed:
        check(client, user, board, edit, django_capture_on_commit_callbacks)
    assert "BoardCards" in str(failed.value)
