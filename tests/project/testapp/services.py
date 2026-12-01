from django.db import transaction
from django.db.models import QuerySet

from django_live_fragments import refresh
from tests.project.testapp.models import Note
from tests.project.testapp.topics import note_topic
from tests.project.testapp.topics import probe_topic


def rename_note(note: Note, title: str) -> None:
    with transaction.atomic():
        note.title = title
        note.save(update_fields=["title"])
        refresh(note_topic(note.pk))


def rename_notes(notes: QuerySet[Note], title: str) -> int:
    # The honest limit: this write calls no refresh(), so it refreshes nothing
    # (docs/spec/index.md#the-package-in-one-paragraph).
    return notes.update(title=title)


def publish_probe(topic: str) -> None:
    with transaction.atomic():
        refresh(probe_topic(topic))
