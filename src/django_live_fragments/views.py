"""The refresh view: one of the two places that read client-supplied data.

See docs/spec/fragments.md#the-refresh-view and docs/spec/security.md#trust-model.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.http import HttpResponse

from django_live_fragments.fragments import fragment_class
from django_live_fragments.fragments import key_is_well_formed
from django_live_fragments.rendering import render_fragment

if TYPE_CHECKING:
    from django.http import HttpRequest


def refresh_view(request: HttpRequest, name: str, key: str | None = None) -> HttpResponse:
    """The fragment `name`, keyed by `key`, inside its wrapper, if the request may see it."""
    # The name and the key are checked before any of the fragment's code runs.
    cls = fragment_class(name)
    if cls is None or (key is not None and not key_is_well_formed(cls, key)):
        raise Http404
    fragment = cls(request, key)
    if not fragment.allowed():
        raise PermissionDenied
    return HttpResponse(render_fragment(fragment))
