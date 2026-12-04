from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.models import User
from django.db import models
from django.db.models import QuerySet


class Board(models.Model):
    name = models.CharField(max_length=200)
    members = models.ManyToManyField(User, related_name="boards")

    def __str__(self) -> str:
        return self.name


def boards_for(user: AbstractBaseUser | AnonymousUser) -> QuerySet[Board]:
    """The boards `user` may see: the scoped query a board's fragments look their key up in."""
    if not user.is_authenticated:
        return Board.objects.none()
    return Board.objects.filter(members__pk=user.pk)


class Card(models.Model):
    class Status(models.TextChoices):
        OPEN = "open"
        DONE = "done"

    board = models.ForeignKey(Board, on_delete=models.CASCADE, related_name="cards")
    title = models.CharField(max_length=200)
    # The list sorts on `position` and filters on `status` (recipes.md#the-services-for-a-list).
    position = models.IntegerField(default=0)
    status = models.CharField(max_length=4, choices=Status.choices, default=Status.OPEN)

    def __str__(self) -> str:
        return self.title
