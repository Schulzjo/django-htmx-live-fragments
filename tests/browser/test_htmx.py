"""The page runs the htmx the run asked for, through `LF_TEST_HTMX` (`tests/htmx.py`)."""

import hashlib
import os
from http import HTTPStatus
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page
from playwright.sync_api import Response

from tests import htmx

# A deferred script runs within milliseconds of the page loading; a loaded CI runner can take seconds.
SCRIPT_MS = 10_000


@pytest.mark.spec("acceptance.md#compatibility")
def test_the_page_runs_the_htmx_it_asked_for(page: Page, live_url: str) -> None:
    # Read here, not through `requested()`, which the server also uses to choose the file.
    version = os.environ.get(htmx.VARIABLE) or htmx.NEWEST
    responses: dict[str, Response] = {}
    page.on("response", lambda response: responses.update({urlsplit(response.url).path: response}))

    page.goto(f"{live_url}/harness/")
    page.wait_for_function("() => window.htmx !== undefined", timeout=SCRIPT_MS)

    assert page.evaluate("htmx.version") == version
    script = responses[f"/static/{htmx.static_path(version)}"]
    assert script.status == HTTPStatus.OK
    assert hashlib.sha256(script.body()).hexdigest() == htmx.VERSIONS[version]


@pytest.mark.spec("acceptance.md#compatibility")
def test_ci_names_the_htmx_version() -> None:
    # Without it every cell of CI's htmx axis would run the default, and pass.
    if os.environ.get("CI", "").lower() in {"", "0", "false"}:
        pytest.skip("CI is unset: LF_TEST_HTMX may default to the newest")
    # A local, so a failure shows the value and not the whole environment.
    named = os.environ.get(htmx.VARIABLE, "")
    assert named in htmx.VERSIONS, f"{htmx.VARIABLE} is {named!r} in CI"
