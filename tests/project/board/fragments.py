"""The board's fragments, autodiscovered by `apps.ready()`."""

import re
from functools import cached_property
from typing import Any

from django.db.models import QuerySet

from django_live_fragments import LiveFragment
from tests.project.board.models import Board
from tests.project.board.models import Card
from tests.project.board.models import boards_for
from tests.project.board.topics import board_cards
from tests.project.board.topics import card_content

PER_PAGE = 2
# A list's key: its board, which cards it shows, and its page (`7-open-p2`).
LIST_KEY = re.compile(r"([0-9]{1,15})-(open|done|all)-p([1-9][0-9]{0,5})")


class CardList(LiveFragment):
    """A page of a board's cards, filtered by status and sorted by position. Its filter and
    page live in its key, since its refresh receives no query string
    (docs/spec/recipes.md#filtered-sorted-and-paginated-lists). Its cards are live items
    (pattern B): a content edit publishes only the card's own topic."""

    name = "board.card_list"
    template = "board/_card_list.html"

    def allowed(self) -> bool:
        return self.board is not None

    def refresh_on(self) -> list[str]:
        return [board_cards(self.board.pk)]  # type: ignore[union-attr]

    def context(self) -> dict[str, Any]:
        return {"cards": list(self.cards)}

    def version(self) -> str:
        return ",".join(str(pk) for pk in self.cards.values_list("pk", flat=True))

    @cached_property
    def parsed(self) -> tuple[int, str, int] | None:
        match = LIST_KEY.fullmatch(self.key or "")
        if match is None:
            return None
        return int(match[1]), match[2], int(match[3])

    @cached_property
    def board(self) -> Board | None:
        if self.parsed is None:
            return None
        return boards_for(self.request.user).filter(pk=self.parsed[0]).first()

    @property
    def cards(self) -> QuerySet[Card]:
        _, view, number = self.parsed  # type: ignore[misc]
        cards = self.board.cards.order_by("position", "pk")  # type: ignore[union-attr]
        if view != "all":
            cards = cards.filter(status=view)
        start = (number - 1) * PER_PAGE
        return cards[start : start + PER_PAGE]


class BoardCard(LiveFragment):
    """One card, refreshed on its own content (docs/spec/recipes.md#pattern-b-a-live-container-with-live-items)."""

    name = "board.card"
    template = "board/_card.html"
    key_type = int

    def allowed(self) -> bool:
        return self.card is not None

    def refresh_on(self) -> list[str]:
        return [card_content(self.card.pk)]  # type: ignore[union-attr]

    def context(self) -> dict[str, Any]:
        return {"card": self.card}

    def version(self) -> str:
        return self.card.title  # type: ignore[union-attr]

    @cached_property
    def card(self) -> Card | None:  # used only on a single-card refresh; seeded at first paint
        return Card.objects.filter(board__in=boards_for(self.request.user), pk=self.key).first()


class BoardCards(LiveFragment):
    """Pattern A: the list is one fragment, its cards plain markup
    (docs/spec/recipes.md#pattern-a-the-list-is-one-fragment)."""

    name = "board.cards"
    template = "board/_cards.html"
    key_type = int

    def allowed(self) -> bool:
        return self.board is not None

    def refresh_on(self) -> list[str]:
        return [board_cards(self.board.pk)]  # type: ignore[union-attr]

    def context(self) -> dict[str, Any]:
        return {"cards": self.cards}

    def version(self) -> str:
        return ",".join(f"{card.pk}:{card.title}" for card in self.cards)

    @cached_property
    def board(self) -> Board | None:
        return boards_for(self.request.user).filter(pk=self.key).first()  # type: ignore[misc]

    @cached_property
    def cards(self) -> list[Card]:  # one batch query, for the render and its version alike
        return list(self.board.cards.order_by("position"))  # type: ignore[union-attr]


class LiveCards(BoardCards):
    """Pattern B's container: it refreshes on membership, and each card is a live item that
    refreshes on its own content (docs/spec/recipes.md#pattern-b-a-live-container-with-live-items)."""

    name = "board.live_cards"
    template = "board/_live_cards.html"

    def version(self) -> str:
        return ",".join(str(card.pk) for card in self.cards)


class CardTable(LiveCards):
    """Pattern B in a table: its template loops inside its own `<table><tbody>`."""

    name = "board.card_table"
    template = "board/_card_table.html"


class CardRow(BoardCard):
    """A card as a table row: its wrapper is the `<tr>`, its template only the cells."""

    name = "board.card_row"
    template = "board/_card_row.html"
    tag = "tr"


def visible_card_ids(request: Any) -> set[int]:
    """The cards the user may see, read once per request, as the recipe writes it
    (docs/spec/recipes.md#pattern-b-a-live-container-with-live-items)."""
    if not hasattr(request, "_visible_card_ids"):
        cards = Card.objects.filter(board__in=boards_for(request.user))
        request._visible_card_ids = set(cards.values_list("pk", flat=True))  # noqa: SLF001
    found: set[int] = request._visible_card_ids  # noqa: SLF001
    return found


class PanelCard(BoardCard):
    """What changes in a card whose buttons sit next to it. A connect checks it against the
    ids read once for the request, and loads no card."""

    name = "board.panel_card"
    template = "board/_panel_card.html"

    def allowed(self) -> bool:
        return int(self.key) in visible_card_ids(self.request)  # type: ignore[arg-type]

    def refresh_on(self) -> list[str]:
        return [card_content(int(self.key))]  # type: ignore[arg-type]


class CardPanel(LiveCards):
    """Pattern B with each fragment inside its item's element, the item's button next to it."""

    name = "board.card_panel"
    template = "board/_card_panel.html"
