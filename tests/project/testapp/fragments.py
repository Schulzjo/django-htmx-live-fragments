"""The test project's fragments, autodiscovered by `apps.ready()`."""

import math
import uuid
from functools import cached_property
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any

from django.db.models import Count
from django.db.models import Max
from django.utils import timezone

from django_live_fragments import LiveFragment
from tests.project.testapp import jobs
from tests.project.testapp import probes
from tests.project.testapp import services
from tests.project.testapp.models import Job
from tests.project.testapp.models import Note
from tests.project.testapp.models import Room
from tests.project.testapp.models import Sale
from tests.project.testapp.models import orders_for
from tests.project.testapp.models import rooms_for
from tests.project.testapp.topics import board_topic
from tests.project.testapp.topics import job_topic
from tests.project.testapp.topics import note_topic
from tests.project.testapp.topics import orders_of
from tests.project.testapp.topics import probe_topic
from tests.project.testapp.topics import room_topic
from tests.project.testapp.topics import sales_topic


class NoteFragment(LiveFragment):
    name = "testapp.note"
    template = "testapp/_note.html"
    key_type = int

    def allowed(self) -> bool:
        return self.note is not None

    def refresh_on(self) -> list[str]:
        # What `services.rename_note` publishes.
        return [note_topic(self.key)]  # type: ignore[arg-type]

    def context(self) -> dict[str, Any]:
        return {"note": self.note}

    def version(self) -> str:
        return self.note.title  # type: ignore[union-attr]

    @cached_property
    def note(self) -> Note | None:
        return Note.objects.filter(pk=self.key).first()  # type: ignore[misc]


class NoteForm(NoteFragment):
    """A note's title next to a form, two of whose inputs are `hx-preserve`
    (docs/spec/recipes.md#forms-and-in-progress-input)."""

    name = "testapp.note_form"
    template = "testapp/_note_form.html"


class NoteBoard(NoteFragment):
    """A container holding the note's own fragment, as a board holds its cards
    (docs/spec/recipes.md#pattern-b-a-live-container-with-live-items). It refreshes on a
    topic of its own, which the tests don't publish: they refresh it by hand."""

    name = "testapp.note_board"
    template = "testapp/_note_board.html"

    def refresh_on(self) -> list[str]:
        return [board_topic(self.key)]  # type: ignore[arg-type]

    def version(self) -> str:
        # Nothing it shows of its own changes: its note is a fragment with a version of its own.
        return str(self.key)


class RoomBase(LiveFragment):
    """A room, for its members only, looked up the recommended way (index.md, rule 1).

    It sets no `name`, so it is an abstract base and isn't registered.
    """

    template = "testapp/_room.html"

    def allowed(self) -> bool:
        return self.room is not None

    def refresh_on(self) -> list[str]:
        # What `services.rename_room` publishes; called only once `allowed()` is true.
        return [room_topic(self.room.pk)]  # type: ignore[union-attr]

    def context(self) -> dict[str, Any]:
        return {"room": self.room}

    def version(self) -> str:
        return self.room.name  # type: ignore[union-attr]

    @cached_property
    def room(self) -> Room | None:
        raise NotImplementedError


class RoomFragment(RoomBase):
    name = "testapp.room"
    key_type = int

    @cached_property
    def room(self) -> Room | None:
        return rooms_for(self.request.user).filter(pk=self.key).first()  # type: ignore[misc]


class RoomByUuidFragment(RoomBase):
    name = "testapp.room_by_uuid"
    key_type = uuid.UUID

    @cached_property
    def room(self) -> Room | None:
        return rooms_for(self.request.user).filter(uuid=self.key).first()  # type: ignore[misc]


class SalesChart(LiveFragment):
    """recipes.md's `SalesChart`, keyed by a report so that tests share no chart. The option
    has an `inside` data zoom, so a chart has a zoom to keep.

    It sets no `name`, so it is an abstract base and isn't registered.
    """

    def allowed(self) -> bool:
        return self.request.user.has_perm("testapp.view_sale")

    def refresh_on(self) -> list[str]:
        return [sales_topic(self.key)]  # type: ignore[arg-type]

    def context(self) -> dict[str, Any]:
        totals = services.sales_totals(self.key)  # type: ignore[arg-type]
        option = {
            "animation": False,
            "xAxis": {"type": "category", "data": [str(day) for day in range(1, len(totals) + 1)]},
            "yAxis": {"type": "value"},
            "dataZoom": [{"type": "inside"}],
            "series": [{"type": "line", "data": totals}],
        }
        return {"option": option, "data_id": f"chart-sales-{self.key}-data"}

    def version(self) -> str:
        # Sales are only ever added: their count and the last one's pk.
        sales = Sale.objects.filter(report=self.key)
        return f"{sales.count()}:{sales.aggregate(last=Max('pk'))['last']}"


class SalesChartA(SalesChart):
    """Option A: re-initialised on every swap."""

    name = "testapp.sales_a"
    template = "testapp/_sales_a.html"


class SalesChartB(SalesChart):
    """Option B: the chart's element is `hx-preserve`, and only its data is swapped."""

    name = "testapp.sales_b"
    template = "testapp/_sales_b.html"


# Once a job is overdue its text changes only when it ends: the next look is for a worker
# that was killed and never calls refresh().
OVERDUE_LOOK = 60


class JobStatus(LiveFragment):
    """recipes.md's job status (docs/spec/recipes.md#replacing-polling). Its version is the
    job's row: progress kept outside the database doesn't change it, and a timed refresh,
    one by hand, swaps anyway."""

    name = "testapp.job_status"
    template = "testapp/_job_status.html"

    def allowed(self) -> bool:
        return True

    def refresh_on(self) -> list[str]:
        return [job_topic(self.key)]  # type: ignore[arg-type]

    def context(self) -> dict[str, Any]:
        key = str(self.key)
        job = Job.objects.get(key=key)
        remaining = job.expected - (timezone.now() - job.started).total_seconds()
        in_transaction = key in jobs.progress
        if in_transaction:
            next_look = 1
        elif remaining > 0:
            next_look = math.ceil(remaining)
        else:
            next_look = OVERDUE_LOOK
        status = SimpleNamespace(
            running=not job.finished,
            overdue=remaining <= 0,
            done=jobs.progress.get(key, 0),
            total=job.total,
        )
        return {"job": status, "next_look": next_look}

    def version(self) -> str:
        job = Job.objects.get(key=self.key)
        return f"{job.total}:{job.finished}"


class OrdersChanged(LiveFragment):
    """recipes.md's empty fragment that says the user's orders changed
    (docs/spec/recipes.md#offering-newer-data), as the recipe writes it."""

    name = "orders.changed"
    template = "orders/_changed.html"  # an empty file

    def allowed(self) -> bool:
        return self.request.user.is_authenticated

    def refresh_on(self) -> list[str]:
        return [orders_of(self.request.user.pk)]  # type: ignore[arg-type]

    def version(self) -> str:
        seen = orders_for(self.request.user).aggregate(count=Count("pk"), last=Max("updated_at"))
        return f"{seen['count']}:{seen['last']}"


class ProbeError(Exception):
    """A probe's planned 500, which the refresh view lets propagate, unmarked; or its planned
    raise at a stream connect, which the stream reports in `failed_refs`."""


def probe_key(key: str) -> str:
    # A planned 404 makes the key malformed for that request, so the refresh view answers it.
    if probes.planned_status(key) == HTTPStatus.NOT_FOUND:
        msg = f"probe {key} is planned to be missing"
        raise ValueError(msg)
    return key


class ProbeFragment(LiveFragment):
    """A fragment whose refresh view answers what a browser test planned (`probes.py`)."""

    name = "testapp.probe"
    template = "testapp/_probe.html"
    key_type = probe_key

    def allowed(self) -> bool:
        if probes.raises(self.key):
            msg = f"probe {self.key} is planned to raise at connect"
            raise ProbeError(msg)
        if probes.skips(self.key):
            return False
        return probes.planned_status(self.key) != HTTPStatus.FORBIDDEN

    def refresh_on(self) -> list[str]:
        # What `POST /probes/<topic>/publish/` publishes.
        return [probe_topic(probes.plan(self.key).topic or self.key)]  # type: ignore[arg-type]

    def version(self) -> str | None:
        # What `POST /probes/<key>/version/` set: a write that publishes nothing.
        return probes.version(self.key)

    def context(self) -> dict[str, Any]:
        if probes.planned_status(self.key) == HTTPStatus.INTERNAL_SERVER_ERROR:
            msg = f"probe {self.key} is planned to fail"
            raise ProbeError(msg)
        plan = probes.plan(self.key)  # type: ignore[arg-type]
        return {
            "n": probes.requests(self.key),  # type: ignore[arg-type]
            "children": plan.children,
            "button": plan.button,
            "target": plan.target,
            "link": plan.link,
            "bare": plan.bare,
        }


class ProbeRow(ProbeFragment):
    name = "testapp.probe_row"
    template = "testapp/_probe_row.html"
    tag = "tr"


class ProbeItem(ProbeFragment):
    name = "testapp.probe_item"
    template = "testapp/_probe_item.html"
    tag = "li"
