"""The topics of docs/spec/recipes.md#live-lists, as the recipe writes them."""


def board_cards(board_id: int) -> str:  # membership: a card added, removed, moved, re-ordered
    return f"board:{board_id}:cards"


def card_content(card_id: int) -> str:  # the content of one card
    return f"card:{card_id}"
