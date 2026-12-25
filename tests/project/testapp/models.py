import uuid

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.models import User
from django.db import models
from django.db.models import QuerySet
from django.utils import timezone


class Note(models.Model):
    title = models.CharField(max_length=200)

    def __str__(self) -> str:
        return self.title


class Room(models.Model):
    name = models.CharField(max_length=200)
    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    members = models.ManyToManyField(User, related_name="rooms")

    def __str__(self) -> str:
        return self.name


def rooms_for(user: AbstractBaseUser | AnonymousUser) -> QuerySet[Room]:
    """The rooms `user` may see: the scoped query a keyed fragment looks its key up in."""
    if not user.is_authenticated:
        return Room.objects.none()
    return Room.objects.filter(members__pk=user.pk)


class Sale(models.Model):
    """A sale in a report: the data `SalesChart` draws (docs/spec/recipes.md#client-side-widgets)."""

    report = models.CharField(max_length=64, db_index=True)
    total = models.IntegerField()

    def __str__(self) -> str:
        return f"{self.report}: {self.total}"


class Job(models.Model):
    """A job of the replacing-polling recipe (docs/spec/recipes.md#replacing-polling). Its
    progress while it runs is kept outside the database, in `testapp.jobs`."""

    key = models.CharField(max_length=64, unique=True)
    total = models.IntegerField()
    # Seconds after `started` past which the job is overdue.
    expected = models.FloatField()
    started = models.DateTimeField(default=timezone.now)
    finished = models.BooleanField(default=False)

    def __str__(self) -> str:
        return self.key
