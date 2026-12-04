"""The recipe's `CardAdmin` (docs/spec/publishing.md#the-django-admin): the admin's own hooks
publish, so the admin needs no signals."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from django.contrib import admin

from django_live_fragments import refresh
from tests.project.board.models import Card
from tests.project.board.topics import board_cards

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.forms import ModelForm
    from django.http import HttpRequest


@admin.register(Card)
class CardAdmin(admin.ModelAdmin):  # type: ignore[type-arg]  # not subscriptable at runtime
    def save_model(self, request: HttpRequest, obj: Card, form: ModelForm[Any], change: bool) -> None:  # noqa: FBT001
        old_board_id = form.initial.get("board")  # None when adding
        super().save_model(request, obj, form, change)
        refresh(board_cards(obj.board_id))
        if old_board_id and old_board_id != obj.board_id:  # a move: the old board lost it
            refresh(board_cards(old_board_id))

    def delete_model(self, request: HttpRequest, obj: Card) -> None:
        board_id = obj.board_id
        super().delete_model(request, obj)
        refresh(board_cards(board_id))

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[Card]) -> None:  # the "delete selected" action
        board_ids = set(queryset.values_list("board_id", flat=True))
        super().delete_queryset(request, queryset)
        for board_id in board_ids:
            refresh(board_cards(board_id))
