from django.http import HttpRequest
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.views.decorators.http import require_POST

from tests.project.testapp import services
from tests.project.testapp.models import Note


def harness(request: HttpRequest) -> HttpResponse:
    return render(request, "testapp/harness.html")


@require_POST
def rename_note(request: HttpRequest, pk: int) -> HttpResponse:
    services.rename_note(get_object_or_404(Note, pk=pk), request.POST["title"])
    return HttpResponse("renamed")
