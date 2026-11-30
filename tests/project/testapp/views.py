import asyncio
import os
from http import HTTPStatus

from django.http import HttpRequest
from django.http import HttpResponse
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.views.decorators.http import require_POST

from django_live_fragments import conf
from django_live_fragments.backends import get_backend
from tests.project.testapp import services
from tests.project.testapp.models import Note
from tests.project.testapp.models import Room
from tests.project.testapp.models import rooms_for


def harness(request: HttpRequest) -> HttpResponse:
    return render(request, "testapp/harness.html")


def harness_process(request: HttpRequest) -> JsonResponse:
    """The process that answered, its backend's class and URL, and its `LIVENESS_INTERVAL`:
    which process of one origin served a request, and what it was started with."""
    backend = type(get_backend())
    return JsonResponse(
        {
            "pid": os.getpid(),
            "backend": f"{backend.__module__}.{backend.__qualname__}",
            "backend_url": conf.live_settings().BACKEND_URL,
            "liveness_interval": conf.LIVENESS_INTERVAL,
        }
    )


def room_page(request: HttpRequest, pk: int) -> HttpResponse:
    """A room's page, seeding its fragment from the user's rooms: the recommended query."""
    room = get_object_or_404(rooms_for(request.user), pk=pk)
    return render(request, "testapp/room_page.html", {"room": room})


def room_page_unscoped(request: HttpRequest, pk: int) -> HttpResponse:
    """The same page seeded from every room: the mistake security.md's attack table names."""
    room = get_object_or_404(Room, pk=pk)
    return render(request, "testapp/room_page.html", {"room": room})


@require_POST
def create_note(request: HttpRequest) -> HttpResponse:
    """A new note with the pk given, answered with it: a test in another process makes its data here."""
    note = Note.objects.create(pk=int(request.POST["pk"]), title=request.POST["title"])
    return HttpResponse(str(note.pk), status=HTTPStatus.CREATED)


@require_POST
def rename_note(request: HttpRequest, pk: int) -> HttpResponse:
    services.rename_note(get_object_or_404(Note, pk=pk), request.POST["title"])
    return HttpResponse("renamed")


@require_POST
async def stop_listener(request: HttpRequest) -> HttpResponse:
    """Cancels this worker's bus listener, as its event loop closing does; 404 if it has none."""
    listener = getattr(get_backend(), "_listeners", {}).get(asyncio.get_running_loop())
    if listener is None:
        return HttpResponse(status=HTTPStatus.NOT_FOUND)
    listener.task.cancel()
    await asyncio.gather(listener.task, return_exceptions=True)
    return HttpResponse("stopped")
