"""The last-resort receiver of docs/spec/publishing.md#signals-as-the-last-resort, for writes
from code that calls no service. Nothing imports it: the board's services publish themselves,
so only the tests of the receiver connect it."""

from typing import Any

from django.db.models.signals import post_delete
from django.db.models.signals import post_save
from django.dispatch import receiver

from django_live_fragments import refresh
from tests.project.board.models import Card
from tests.project.board.topics import board_cards


@receiver([post_save, post_delete], sender=Card)
def refresh_board(sender: type[Card], instance: Card, raw: bool = False, **kwargs: Any) -> None:  # noqa: FBT001, FBT002
    if not raw:  # skip fixtures (loaddata)
        refresh(board_cards(instance.board_id))
