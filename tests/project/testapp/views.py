from django.http import HttpRequest
from django.http import HttpResponse
from django.shortcuts import render


def harness(request: HttpRequest) -> HttpResponse:
    return render(request, "testapp/harness.html")
