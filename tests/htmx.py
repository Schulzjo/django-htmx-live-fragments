"""The htmx versions the browser tests run against, and the one a run asks for (`LF_TEST_HTMX`).

Each file is `dist/htmx.js` from `https://registry.npmjs.org/htmx.org/-/htmx.org-<version>.tgz`,
byte for byte, in the test project's static files. CI's browser job runs each version
(docs/spec/acceptance.md#compatibility); a run that names none gets the newest.
"""

import os

from django.core.exceptions import ImproperlyConfigured

VARIABLE = "LF_TEST_HTMX"
# The sha256 of each version's `dist/htmx.js`.
VERSIONS = {
    "2.0.4": "cb0a99bf91c36bdd39e0c9d4677c579e8202f9a58db5f0c59c90085ea0e41275",
    "2.0.11": "30612ca7e3d3baf407481f1798281c4481dcb93390a9722d328ce07290250426",
}
NEWEST = "2.0.11"

# `dist/response-targets.js` from
# `https://registry.npmjs.org/htmx-ext-response-targets/-/htmx-ext-response-targets-2.0.4.tgz`,
# byte for byte, and its sha256: the extension recipes.md#htmx-inside-a-fragment names.
RESPONSE_TARGETS = "testapp/response-targets-2.0.4.js"
RESPONSE_TARGETS_SHA256 = "811d992edad4523f12f999688668b79cb2900e57a43c41eb0c26ae7f6669c418"


def requested() -> str:
    """The version `LF_TEST_HTMX` names, the newest when it is unset."""
    version = os.environ.get(VARIABLE) or NEWEST
    if version not in VERSIONS:
        message = f"{VARIABLE}: {version!r} is not one of {', '.join(VERSIONS)}"
        raise ImproperlyConfigured(message)
    return version


def static_path(version: str) -> str:
    """The version's file, as `{% static %}` names it."""
    return f"testapp/htmx-{version}.js"
