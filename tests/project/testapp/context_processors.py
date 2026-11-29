from django.conf import settings
from django.http import HttpRequest

from tests import htmx as versions


def htmx(request: HttpRequest) -> dict[str, str]:
    """`htmx_script`, the static path of the htmx `LF_TEST_HTMX` names, for `testapp/base.html`."""
    return {"htmx_script": versions.static_path(settings.LF_TEST_HTMX)}
