import time

from django.db import transaction
from django.db.models import F
from django.db.models import QuerySet

from django_live_fragments import refresh
from tests.project.testapp import jobs
from tests.project.testapp.models import Job
from tests.project.testapp.models import Note
from tests.project.testapp.models import Order
from tests.project.testapp.models import Room
from tests.project.testapp.models import Sale
from tests.project.testapp.topics import job_topic
from tests.project.testapp.topics import note_topic
from tests.project.testapp.topics import orders_of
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


def start_job(key: str, total: int, expected: float) -> None:
    with transaction.atomic():
        Job.objects.create(key=key, total=total, expected=expected)
        refresh(job_topic(key))


def run_job(key: str) -> None:
    """Runs the job in one transaction, writing its progress outside the database and
    refreshing its topic at each file; a test lets it take each step after the first."""
    try:
        with transaction.atomic():
            job = Job.objects.get(key=key)
            for done in range(1, job.total + 1):
                jobs.progress[key] = done
                refresh(job_topic(key))
                if not jobs.steps(key).acquire(timeout=jobs.STEP_TIMEOUT):
                    raise TimeoutError(key)
            job.finished = True
            job.save(update_fields=["finished"])
    finally:
        jobs.progress.pop(key, None)


def finish_job(key: str) -> None:
    with transaction.atomic():
        Job.objects.filter(key=key).update(finished=True)
        refresh(job_topic(key))


def add_file(key: str) -> None:
    """The job finds one more file."""
    with transaction.atomic():
        Job.objects.filter(key=key).update(total=F("total") + 1)
        refresh(job_topic(key))


def add_order(owner_pk: int, title: str) -> Order:
    with transaction.atomic():
        order = Order.objects.create(owner_id=owner_pk, title=title)
        refresh(orders_of(owner_pk))
    return order
