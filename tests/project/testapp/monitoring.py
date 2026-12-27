# The recipe as docs/spec/recipes.md prints it, from the third line on, so unannotated.
# mypy: ignore-errors
# monitoring.py, in an app of yours
import logging
from http import HTTPStatus
from inspect import iscoroutinefunction

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.utils.decorators import sync_and_async_middleware
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

logger = logging.getLogger("live_fragment_checks")


def _count(request, response):
    # A fragment the refresh view answered. htmx names itself in every refresh; a check is a plain fetch.
    shown = response.status_code == HTTPStatus.OK and response.get("LF-Response") == "1"
    if shown and "HX-Request" not in request.headers:
        logger.info("checked %s", request.path)
    return response


@sync_and_async_middleware
def count_checks(get_response):
    if iscoroutinefunction(get_response):

        async def middleware(request):
            return _count(request, await get_response(request))

    else:

        def middleware(request):
            return _count(request, get_response(request))

    return middleware


@csrf_exempt  # sendBeacon can't send the token; all a forged request could do is write one line
@login_required
@require_POST
def report(request):
    text = request.body[:2000].decode(errors="replace")
    logger.error("reported by %s: %r", request.user, text)
    return HttpResponse(status=HTTPStatus.NO_CONTENT)
