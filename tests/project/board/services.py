"""The services of docs/spec/recipes.md#the-services-for-a-list and `move_card` of
docs/spec/publishing.md#publish-where-the-change-happens: each business event publishes
what it affects, from inside its transaction."""

from typing import Any

from django.db import transaction

from django_live_fragments import refresh
from tests.project.board.models import Board
from tests.project.board.models import Card
from tests.project.board.topics import board_cards
from tests.project.board.topics import card_content


def create_card(board: Board, **fields: Any) -> Card:
    with transaction.atomic():
        new = board.cards.create(**fields)
        refresh(board_cards(board.pk))
    return new


def edit_card(card: Card, **fields: Any) -> None:
    with transaction.atomic():
        for name, value in fields.items():
            setattr(card, name, value)
        card.save(update_fields=list(fields))
        refresh(card_content(card.pk))
        if fields.keys() & {"position", "status"}:  # the fields the list sorts or filters on
            refresh(board_cards(card.board_id))


def delete_card(card: Card) -> None:
    board_id = card.board_id
    with transaction.atomic():
        card.delete()
        refresh(board_cards(board_id))


def move_card(card: Card, to_board: Board) -> None:
    from_board = card.board
    with transaction.atomic():
        card.board = to_board
        card.save(update_fields=["board"])
        refresh(board_cards(from_board.pk))
        refresh(board_cards(to_board.pk))


def edit_listed_card(card: Card, **fields: Any) -> None:
    """`edit_card` for a board shown in pattern A, whose list renders the cards' content: it
    publishes the board's membership topic for every edit (recipes.md#the-services-for-a-list)."""
    with transaction.atomic():
        for name, value in fields.items():
            setattr(card, name, value)
        card.save(update_fields=list(fields))
        refresh(card_content(card.pk))
        refresh(board_cards(card.board_id))
