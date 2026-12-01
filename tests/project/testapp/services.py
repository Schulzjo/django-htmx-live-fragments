import time

from django.db import transaction
from django.db.models import QuerySet

from django_live_fragments import refresh
from tests.project.testapp.models import Note
from tests.project.testapp.models import Room
from tests.project.testapp.models import Sale
from tests.project.testapp.topics import note_topic
from tests.project.testapp.topics import probe_topic
from tests.project.testapp.topics import room_topic
from tests.project.testapp.topics import sales_topic


def rename_note(note: Note, title: str) -> None:
    with transaction.atomic():
        note.title = title
        note.save(update_fields=["title"])
        refresh(note_topic(note.pk))


def burst_note(note: Note, count: int, over_ms: int) -> None:
    """Renames `note` to "1", "2", … "<count>", each in a transaction of its own, spread over `over_ms`."""
    for n in range(1, count + 1):
        rename_note(note, str(n))
        if n < count:
            time.sleep(over_ms / 1000 / (count - 1))


def rename_room(room: Room, name: str) -> None:
    with transaction.atomic():
        room.name = name
        room.save(update_fields=["name"])
        refresh(room_topic(room.pk))


def rename_notes(notes: QuerySet[Note], title: str) -> int:
    # The honest limit: this write calls no refresh(), so it refreshes nothing
    # (docs/spec/index.md#the-package-in-one-paragraph).
    return notes.update(title=title)


def publish_probe(topic: str) -> None:
    with transaction.atomic():
        refresh(probe_topic(topic))


def record_sale(report: str, total: int) -> None:
    with transaction.atomic():
        Sale.objects.create(report=report, total=total)
        refresh(sales_topic(report))


def sales_totals(report: str) -> list[int]:
    """The report's totals, in the order they were recorded."""
    return list(Sale.objects.filter(report=report).order_by("pk").values_list("total", flat=True))
