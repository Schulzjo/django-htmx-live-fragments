"""The refresh view and the stream view: the two places that read client-supplied data.

See docs/spec/fragments.md#the-refresh-view, docs/spec/stream.md#the-stream-view and
docs/spec/security.md#trust-model.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import ImproperlyConfigured
from django.core.handlers.asgi import ASGIRequest
from django.db import connections
from django.db import transaction
from django.http import HttpResponse
from django.http import HttpResponseBadRequest
from django.views.decorators.cache import never_cache

from django_live_fragments import stream
from django_live_fragments.fragments import fragment_class
from django_live_fragments.fragments import is_allowed
from django_live_fragments.fragments import ref_is_well_formed
from django_live_fragments.rendering import render_fragment

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest
    from django.http import StreamingHttpResponse


@login_not_required
@never_cache
def refresh_view(request: HttpRequest, name: str, key: str | None = None) -> HttpResponse:
    """The fragment `name`, keyed by `key`, inside its wrapper, if the request may see it.

    Only the 200, 403 and 404 it answers itself are marked; an exception propagates, unmarked.
    """
    # The name and the key are checked before any of the fragment's code runs.
    cls = fragment_class(name)
    if cls is None or not ref_is_well_formed(cls, key):
        return _marked(HttpResponse(status=HTTPStatus.NOT_FOUND))
    fragment = cls(request, key)
    if not is_allowed(fragment):
        return _marked(HttpResponse(status=HTTPStatus.FORBIDDEN))
    return _marked(HttpResponse(render_fragment(fragment)))


def _marked(response: HttpResponse) -> HttpResponse:
    # The client acts on a status only with this header: decision a-response-counts-only-from-the-refresh-view.
    response["LF-Response"] = "1"
    return response


def _non_atomic_requests_for_every_database[View: Callable[..., Any]](view: View) -> View:
    # Django refuses to wrap an async view in a transaction: under ATOMIC_REQUESTS, every stream would be a 500.
    for alias in connections:
        view = transaction.non_atomic_requests(using=alias)(view)
    return view


@login_not_required
@_non_atomic_requests_for_every_database
async def stream_view(request: HttpRequest) -> StreamingHttpResponse | HttpResponse:
    """The page's one stream: `?f=` names its refs, `since` where its catch-up starts."""
    if not isinstance(request, ASGIRequest):
        # A WSGI server consumes the stream to its end before it sends a byte.
        msg = (
            "The stream view needs an ASGI server, such as uvicorn: under WSGI a stream sends "
            "nothing until it ends, so no fragment would ever refresh."
        )
        raise ImproperlyConfigured(msg)
    refs = request.GET.getlist("f")
    if not refs:
        return HttpResponseBadRequest()
    # EventSource's retries repeat the URL and add the header, so the header is newer.
    last_event_id = request.headers.get("Last-Event-ID")
    since = request.GET.get("since") if last_event_id is None else last_event_id
    dropped = stream.parse_dropped(request.GET.get("dropped"))
    return await stream.connect(request, refs, stream.parse_since(since), dropped)
