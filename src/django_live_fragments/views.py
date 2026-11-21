"""The refresh view: one of the two places that read client-supplied data.

See docs/spec/fragments.md#the-refresh-view and docs/spec/security.md#trust-model.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse
from django.views.decorators.cache import never_cache

from django_live_fragments.fragments import fragment_class
from django_live_fragments.fragments import key_is_well_formed
from django_live_fragments.rendering import render_fragment

if TYPE_CHECKING:
    from django.http import HttpRequest


@login_not_required
@never_cache
def refresh_view(request: HttpRequest, name: str, key: str | None = None) -> HttpResponse:
    """The fragment `name`, keyed by `key`, inside its wrapper, if the request may see it.

    Only the 200, 403 and 404 it answers itself are marked; an exception propagates, unmarked.
    """
    # The name and the key are checked before any of the fragment's code runs.
    cls = fragment_class(name)
    if cls is None or (key is not None and not key_is_well_formed(cls, key)):
        return _marked(HttpResponse(status=HTTPStatus.NOT_FOUND))
    fragment = cls(request, key)
    if not fragment.allowed():
        return _marked(HttpResponse(status=HTTPStatus.FORBIDDEN))
    return _marked(HttpResponse(render_fragment(fragment)))


def _marked(response: HttpResponse) -> HttpResponse:
    # The client acts on a status only with this header: decision a-response-counts-only-from-the-refresh-view.
    response["LF-Response"] = "1"
    return response
